# nm_backend.gd — RenderingDevice executor for the Noisemaker render graph.
# Mirrors the WebGL2 GPGPU model (reference/04 §5 backend contract): every pass is
# a fullscreen fragment draw into a color attachment; "compute" passes are render
# passes with MRT. Ported structurally from the Unity NMRenderBackend.cs.
#
# Two uniform models, both a single packed `vec4 data[N]` UBO at set 0, binding 0:
#   - Effects WITH a reference uniformLayout (noise/cell/gradient/...): the shader
#     declares `data[N]` and reads `data[i].comp` verbatim from the WGSL. The backend
#     packs engine globals + params by that layout.
#   - Effects WITHOUT one (solid/osc2d/blur/...): the backend SYNTHESIZES a layout
#     (fixed engine header in slots 0-2, params from slot 3) and INJECTS the UBO decl
#     plus `#define <name> data[slot].comp` after #version, so the shader uses bare
#     reference names (ports near-verbatim from the GLSL). Same packer either way.
# Input textures bind at set 0, binding 1.. in pass.inputs order. blit is special:
# sampler `src` at binding 0, no UBO.
#
# Compile-time defines (NOISE_TYPE, LOOP_OFFSET) are injected after #version; shaders
# are cached per (program, define-set).
#
# Coordinates: Godot RenderingDevice is top-left origin / Vulkan Y-down clip, same as
# WGSL — port from WGSL, NO per-effect Y-flip. A single global flip at present (see
# save_surface_png) reconciles to the webgl2/GLSL golden.
extends RefCounted

const SinkManager := preload("res://addons/noisemaker/runtime/sink.gd")
const FrameExportQueue := preload("res://addons/noisemaker/runtime/frame_export.gd")
const RenderingDeviceFrameExport := preload("res://addons/noisemaker/runtime/rendering_device_frame_export.gd")
const ShaderDiagnostics := preload("res://addons/noisemaker/runtime/shader_diagnostics.gd")
const SimulationClock := preload("res://addons/noisemaker/runtime/simulation_clock.gd")
const ShadersPragma := preload("res://addons/noisemaker/compiler/lang/shaders_pragma.gd")

const FULLSCREEN_VS := """#version 450
layout(location = 0) in vec2 vpos;
layout(location = 0) out vec2 v_uv;
void main() { v_uv = vpos * 0.5 + 0.5; gl_Position = vec4(vpos, 0.0, 1.0); }
"""

const BLIT_FS := """#version 450
layout(set = 0, binding = 0) uniform sampler2D src;
layout(location = 0) in vec2 v_uv;
layout(location = 0) out vec4 frag;
void main() { frag = texture(src, v_uv); }
"""

# Shared resample shader (reference webgpu.js RESAMPLE_WGSL fsMip/fsScale): a
# fullscreen triangle reading the source with texelFetch (works for filterable
# and unfilterable float formats alike). Both modes sample the SOURCE PIXEL
# CENTER nearest each destination pixel center — ((2*px+1)*src)/(2*dst) in exact
# integer math, clamped to the source extent — the pick webgl2.js's NEAREST
# blitFramebuffer and the upstream mip-resize readback (5x3 -> 7x5) require.
# Mode 0 targets the next mip level (dst defaults to max(src/2, 1)); mode 1
# resamples the source to the destination size (persistent-texture recreation).
# Params = (srcWidth, srcHeight, srcMip, mode); Dims = (dstWidth, dstHeight, _, _).
const MIP_FS := """#version 450
layout(set = 0, binding = 0) uniform sampler2D src;
layout(set = 0, binding = 1) uniform Params { ivec4 p; ivec4 d; };
layout(location = 0) out vec4 frag;
void main() {
	ivec2 px = ivec2(gl_FragCoord.xy);
	ivec2 srcSize = max(ivec2(p.x, p.y), ivec2(1));
	ivec2 dstSize = (p.w == 0) ? max(srcSize / 2, ivec2(1)) : max(ivec2(d.x, d.y), ivec2(1));
	ivec2 coord = min(((2 * px + ivec2(1)) * srcSize) / (2 * dstSize), srcSize - ivec2(1));
	frag = texelFetch(src, coord, p.z);
}
"""

# Engine-provided globals (reference/04 §10.1), sourced from the runtime.
# aspectInv / invFullResolution are CPU-computed reciprocals of aspectRatio and
# fullResolution (reference pipeline.js getUniforms): reference shaders multiply
# by them instead of dividing so both of the reference's backends evaluate the
# same correctly-rounded multiply.
const NMHash := preload("res://addons/noisemaker/runtime/nm_hash.gd")
const ViewContext := preload("res://addons/noisemaker/runtime/view_context.gd")
const ProgramCamera := preload("res://addons/noisemaker/compiler/graph/program_camera.gd")
const DiscreteInt := preload("res://addons/noisemaker/compiler/lang/discrete_int.gd")
const FuncExpr := preload("res://addons/noisemaker/runtime/func_expr.gd")
const ENGINE_GLOBALS := {
	"resolution": true, "time": true, "aspectRatio": true, "tileOffset": true,
	"fullResolution": true, "renderScale": true, "deltaTime": true, "frame": true,
	"aspectInv": true, "invFullResolution": true,
	"viewMatrix": true, "projectionMatrix": true, "inverseViewProjection": true,
	"viewPosition": true, "viewNear": true, "viewFar": true, "viewTanHalfFov": true,
	"viewOrthoHeight": true,
}

# GLSL keywords. A global whose uniform name is one (pointsEmit's `layout`)
# gets no synthesized macro: its pass reads the value under another name.
const GLSL_KEYWORDS := {
	"attribute": true, "const": true, "uniform": true, "varying": true, "buffer": true,
	"shared": true, "coherent": true, "volatile": true, "restrict": true,
	"readonly": true, "writeonly": true, "layout": true, "centroid": true, "flat": true,
	"smooth": true, "noperspective": true, "patch": true, "sample": true, "break": true,
	"continue": true, "do": true, "for": true, "while": true, "switch": true,
	"case": true, "default": true, "if": true, "else": true, "subroutine": true,
	"in": true, "out": true, "inout": true, "float": true, "double": true, "int": true,
	"void": true, "bool": true, "true": true, "false": true, "invariant": true,
	"precise": true, "discard": true, "return": true, "mat2": true, "mat3": true,
	"mat4": true, "vec2": true, "vec3": true, "vec4": true, "ivec2": true, "ivec3": true,
	"ivec4": true, "bvec2": true, "bvec3": true, "bvec4": true, "uint": true,
	"uvec2": true, "uvec3": true, "uvec4": true, "lowp": true, "mediump": true,
	"highp": true, "precision": true, "struct": true,
}

# Fixed engine header for synthesized (no-layout) effect layouts.
const ENGINE_SYNTH := {
	"resolution": {"slot": 0, "components": "xy"},
	"time": {"slot": 0, "components": "z"},
	"aspectRatio": {"slot": 0, "components": "w"},
	"tileOffset": {"slot": 1, "components": "xy"},
	"fullResolution": {"slot": 1, "components": "zw"},
	"renderScale": {"slot": 2, "components": "x"},
	"deltaTime": {"slot": 2, "components": "y"},
	"frame": {"slot": 2, "components": "z"},
	"aspectInv": {"slot": 2, "components": "w"},
	"invFullResolution": {"slot": 3, "components": "xy"},
}

const AUTOMATION_FIELD_RANGES := {
	"unit": {"min": 0.0, "max": 1.0},
	"oscillatorSpeed": {"min": -20.0, "max": 20.0},
	"oscillatorOffset": {"min": -1.0, "max": 1.0},
	"oscillatorSeed": {"min": 1.0, "max": 9999.0},
	"midiSensitivity": {"min": 0.0, "max": 10.0},
}
const MAX_AUTOMATION_DEPTH := 8
const INTEGRATION_RULES := [
	{
		"nodes": [-0.9894009349916499, -0.9445750230732326, -0.8656312023878318, -0.755404408355003,
			-0.6178762444026438, -0.4580167776572274, -0.2816035507792589, -0.0950125098376374,
			0.0950125098376374, 0.2816035507792589, 0.4580167776572274, 0.6178762444026438,
			0.755404408355003, 0.8656312023878318, 0.9445750230732326, 0.9894009349916499],
		"weights": [0.0271524594117541, 0.0622535239386479, 0.0951585116824928, 0.1246289712555339,
			0.1495959888165767, 0.1691565193950025, 0.1826034150449236, 0.1894506104550685,
			0.1894506104550685, 0.1826034150449236, 0.1691565193950025, 0.1495959888165767,
			0.1246289712555339, 0.0951585116824928, 0.0622535239386479, 0.0271524594117541],
	},
	{
		"nodes": [-0.9602898564975363, -0.7966664774136267, -0.525532409916329,
			-0.1834346424956498, 0.1834346424956498, 0.525532409916329,
			0.7966664774136267, 0.9602898564975363],
		"weights": [0.1012285362903763, 0.2223810344533745, 0.3137066458778873,
			0.362683783378362, 0.362683783378362, 0.3137066458778873,
			0.2223810344533745, 0.1012285362903763],
	},
	{
		"nodes": [-0.8611363115940526, -0.3399810435848563, 0.3399810435848563, 0.8611363115940526],
		"weights": [0.3478548451374538, 0.6521451548625461, 0.6521451548625461, 0.3478548451374538],
	},
	{"nodes": [-0.5773502691896257, 0.5773502691896257], "weights": [1.0, 1.0]},
]

var rd: RenderingDevice
var addon_dir: String
var _override_shaders_dir: String = ""
var _override_effects_dir: String = ""
var _active_legacy_1x: bool = false
var _program_seed: int = 0
var last_resolve_error: String = ""
var screen: Vector2i
var _sampler: RID
var _vfmt: int
var _varr: RID
var _vbuf: RID             # fullscreen-triangle vertex buffer behind _varr (freed on close)
var _vfmt_empty: int        # no vertex format for procedural point/billboard/mesh draws
var _shaders := {}
var _pipelines := {}
var _textures := {}
var _external_texture_ids := {}
var _depth_textures := {}
var _tex_dims := {}         # texId -> Vector2i(w,h); count:"input" deposit draws derive agent count = w*h
var _tex_fmt := {}          # texId -> RenderingDevice DATA_FORMAT_*; lets the snapshot read the render surface in its real format (rgba8 vs rgba16f)
var _effect_defs := {}
var _synth_cache := {}      # "ns/fn" -> synthesized layout
var render_surface_tex := ""
var _time := 0.25
var _has_time_reference := false
var _render_scale := 1.0
# Tiled-export context (the reference's calculateTileGrid): when set, fullResolution
# reports the full render size and tileOffset the current tile canvas's origin in
# full-render pixels, while resolution and the pass targets stay at the canvas size.
# ZERO disables tiling (fullResolution == screen, tileOffset == 0).
var _tile_full_resolution := Vector2i.ZERO
var _tile_offset := Vector2.ZERO
# The view globals for the last (screen, tile offset, full resolution, camera).
var _view_globals := {}
var _view_globals_key := []
# The graph's program camera ({source, fields, bound}) and the camera the view
# is latched from: its literal fields, and each bound field at the value it
# selected at the last frame whose camera was valid (reference CanvasRenderer
# _commitProgramCamera and _preflightCamera).
var _program_camera := {}
var _camera_state := {}
var _camera_state_time := NAN
# Normalized frame delta and frame index, threaded into _engine_value.
var _delta_time := 0.0
var _frame_index := 0
# The fixed-step simulation clock (reference Pipeline.clock). render() starts
# every call from freshly allocated surfaces, so it resets the clock as well.
var _simulation_clock = SimulationClock.new()
var _mesh_attribute_re: RegEx = null
var _legacy_pragma_re: RegEx = null
var sink_manager := SinkManager.new({"onError": _report_sink_error})
var _export_queues := []   # FrameExportQueues this backend created (closed on teardown)
var _closed := false
# Textures THIS backend allocated (RIDs created by _make_tex, _make_sampled_float_tex,
# and _depth_texture). Only these are released by teardown or by allocation-replacement
# frees: a consumer may inject its own texture into the backend's maps (e.g. an
# externally-owned render surface for sink/export submission — see the frame-export
# probe's "probe" texture) and remains its owner (ownership contract).
var _owned_textures := {}
# Graph-swap reclamation (reference compiler.js swapGraph -> Pipeline
# .pruneReplacedResources, upstream 4478591d): texture ids the last-allocated
# graph owns. The next allocate_textures() frees what that graph leaves behind.
var _active_texture_ids := {}

# Double-buffered "ping-pong" surfaces (reference/04 §6/§8/§10). A `global_<name>`
# texId that is BOTH read and written by passes gets a physical read/write texture
# pair; inputs resolve to the current read buffer, outputs to the current write
# buffer, swapped within-frame after each write and at end-of-frame (state surfaces
# persist their final binding, display surfaces toggle). Write-only globals (o0, the
# present target) stay as flat single textures — see allocate_textures.
var _surfaces := {}        # bareName -> {"read": texId, "write": texId}
var _feedback_persist := {}  # bareName -> true; read-before-write surfaces whose end-of-frame swap PERSISTS the final bindings (reference pipeline.js _feedbackSurfaces)
var _frame_read := {}      # bareName -> texId (this frame's read buffer)
var _frame_write := {}     # bareName -> texId (this frame's write target)
var _pingpong := {}        # global texId -> bareName (the double-buffered set)
var _black_tex: RID        # 1x1 zero texture bound for "none" inputs (reference BlackTex)
var _samplers := {}        # shader cache_key -> [{"name":String,"binding":int}]
var _sampler_re: RegEx
# Matches particle state-node surface names (isStateSurface). Compiled at
# declaration so the predicate is usable before setup() (plan/capture paths).
var _state_node_re := RegEx.create_from_string("^(xyz|vel|rgba|points_trail)_node_\\d+$")
var _audio_waveform := PackedFloat32Array()
var _audio_spectrum := PackedFloat32Array()
var _audio_layouts := {}
var _midi_state = null
var _audio_state = null
var _max_texture_size_2d := 0
var _max_color_bytes_per_sample := 0
# Texture allocation policies (reference compiler.js extractTextureSpecs):
# `mipmaps: true` allocates a full mip chain regenerated after each frame's passes;
# `persistent: true` preserves contents when a texture is recreated at a new size.
var _mip_sampler: RID     # linear + linear mipmap filtering for mipmapped inputs
var _tex_mip := {}        # texId -> mip level count (1 = no chain)
var _mip_targets: Array = []  # texture ids whose chains regenerate each frame
var _mip_shader: RID
var _mip_pipelines := {}  # fb format -> render pipeline
var _mip_scratch := {}    # Vector2i -> RID temp textures for mip-level renders

# Texture pooling (reference pipeline.js consumeResourceAllocationPlan).
# Opt-in via set_texture_pooling(true): virtual (non-global) textures the
# analyzer grouped onto one physical id (graph.allocations) share a single
# backend texture. Default off preserves the historical one-texture-per-virtual
# behavior for every existing program.
var texture_pooling := false
var _texture_aliases := {}  # virtualId -> storageId for pooled textures (rebuilt per allocate_textures)
# Structured shader/compiler diagnostics (reference f83a427e, backends/diagnostics.js).
# Last failure normalized to the one diagnostic union; empty until a failure.
var last_shader_diagnostic: Dictionary = {}
var _shader_diag = ShaderDiagnostics.new()
var _warned_fallback_keys := {}   # dedupe keys for recorded fallback diagnostics
var _passes_executed := 0
var _passes_skipped := 0

func get_pass_stats() -> Dictionary:
	return {"executed": _passes_executed, "skipped": _passes_skipped}

# TexId of the texture the render surface is read FROM. A double-buffered
# surface lives in _pingpong as <id>_read / <id>_write halves, so the flat
# _textures[render_surface_tex] entry does not exist and cannot be presented;
# resolve this frame's read half instead (reference Pipeline.present /
# capture resolve the current read texture). "" when no surface is selected or
# the surface has no allocated half.
func _render_surface_read_tex_id() -> String:
	if render_surface_tex == "":
		return ""
	if _pingpong.has(render_surface_tex):
		var bare = _pingpong[render_surface_tex]
		if not (bare is String):
			return ""
		if _frame_read.has(bare):
			return str(_frame_read[bare])
		var rec = _surfaces.get(bare, {})
		if rec is Dictionary and rec.has("read"):
			return str(rec["read"])
		return ""
	return render_surface_tex

# RID of the texture the render surface is read FROM (invalid when missing).
func _render_surface_rid() -> RID:
	var tex_id := _render_surface_read_tex_id()
	if tex_id == "":
		return RID()
	return _textures.get(tex_id, RID())

func render_surface_texture() -> RID:
	return _render_surface_rid()

# Select the tiled-export context for subsequent passes: render targets keep the
# canvas size while fullResolution and tileOffset place the canvas inside the full
# render. tileOffset is the canvas origin in full-render pixels, in GL (bottom-left)
# coordinates, matching the reference's calculateTileGrid. Passing full_resolution
# Vector2i.ZERO clears the context.
func set_tile_context(full_resolution: Vector2i, tile_offset: Vector2) -> void:
	_tile_full_resolution = full_resolution
	_tile_offset = tile_offset

func setup(p_rd: RenderingDevice, p_addon_dir: String, p_screen: Vector2i) -> void:
	if _closed:
		push_error("Noisemaker backend is closed")
		return
	rd = p_rd
	addon_dir = p_addon_dir
	screen = p_screen
	_max_texture_size_2d = rd.limit_get(RenderingDevice.LIMIT_MAX_TEXTURE_SIZE_2D)
	_max_color_bytes_per_sample = _probe_color_bytes_per_sample()
	# NEAREST + clamp-to-edge — matches the reference WebGL2 backend's effect render
	# targets (webgl2.js:130-131/221-222 set gl.NEAREST). Effects sample at texel centers
	# or integer-texel offsets (where NEAREST == LINEAR), so this is invisible to them;
	# but coord-resampling filters (pixels, warps, polar, lens…) that sample BETWEEN texels
	# need NEAREST to fetch one texel rather than blending two. (3D volumes use LINEAR —
	# add a separate sampler when 3D lands.)
	var ss := RDSamplerState.new()
	ss.min_filter = RenderingDevice.SAMPLER_FILTER_NEAREST
	ss.mag_filter = RenderingDevice.SAMPLER_FILTER_NEAREST
	ss.repeat_u = RenderingDevice.SAMPLER_REPEAT_MODE_CLAMP_TO_EDGE
	ss.repeat_v = RenderingDevice.SAMPLER_REPEAT_MODE_CLAMP_TO_EDGE
	_sampler = rd.sampler_create(ss)
	# Mipmap-capable sampler for inputs to textures authored with `mipmaps: true`
	# (reference webgpu.js 'mipmap' sampler: linear min/mag/mipmap, clamp-to-edge).
	var ms := RDSamplerState.new()
	ms.min_filter = RenderingDevice.SAMPLER_FILTER_LINEAR
	ms.mag_filter = RenderingDevice.SAMPLER_FILTER_LINEAR
	ms.repeat_u = RenderingDevice.SAMPLER_REPEAT_MODE_CLAMP_TO_EDGE
	ms.repeat_v = RenderingDevice.SAMPLER_REPEAT_MODE_CLAMP_TO_EDGE
	# Godot 4.7 renamed RDSamplerState.mipmap_filter to mip_filter; keep both
	# engines working (4.5/4.6 ship mipmap_filter, 4.7+ ships mip_filter).
	ms.set("mip_filter" if "mip_filter" in ms else "mipmap_filter",
			RenderingDevice.SAMPLER_FILTER_LINEAR)
	_mip_sampler = rd.sampler_create(ms)
	# 1x1 zero texture bound for "none" sampler inputs so binding indices stay aligned
	# with the shader's declared samplers (matches the reference backend's BlackTex).
	_black_tex = _make_tex(1, 1, _data_format("rgba16f"))
	# Parses `layout(... binding = N) uniform sampler2D NAME;` so set-0 inputs can be
	# bound BY NAME (both reference backends bind by name) — a pass may list more inputs
	# than the shader uses (e.g. cellularAutomata's render pass), and the SPIR-V compiler
	# strips unused samplers, so only declared+used names may be bound.
	_sampler_re = RegEx.new()
	_sampler_re.compile("binding\\s*=\\s*(\\d+)\\s*\\)\\s*uniform\\s+sampler2D\\s+(\\w+)")
	var verts := PackedFloat32Array([-1.0, -1.0, 3.0, -1.0, -1.0, 3.0])
	var vb := verts.to_byte_array()
	var vbuf := rd.vertex_buffer_create(vb.size(), vb)
	var attr := RDVertexAttribute.new()
	attr.location = 0
	attr.format = RenderingDevice.DATA_FORMAT_R32G32_SFLOAT
	attr.stride = 8
	attr.offset = 0
	_vfmt = rd.vertex_format_create([attr])
	_varr = rd.vertex_array_create(3, _vfmt, [vbuf])
	_vbuf = vbuf
	# No-vertex-input format: agent deposit passes draw N procedural vertices (gl_VertexIndex
	# indexes the agent state textures) with NO vertex buffer. A pipeline built with
	# INVALID_FORMAT_ID does not expect a bound vertex array — see execute_pass custom-draw path.
	# (An empty vertex_format_create([]) still makes the pipeline demand a vertex array.)
	_vfmt_empty = RenderingDevice.INVALID_FORMAT_ID
	_ensure_audio_storage()
	sink_manager.configure({
		"width": screen.x,
		"height": screen.y,
		"format": "rgba8unorm",
		"colorSpace": "srgb",
		"alphaMode": "straight",
		"fps": 60.0,
	})


func set_texture_pooling(enabled: bool) -> void:
	texture_pooling = enabled


func add_sink(sink) -> Callable:
	return sink_manager.add(sink)


func should_defer_render() -> bool:
	return sink_manager.should_defer_render()


func shouldDeferRender() -> bool:
	return should_defer_render()


func _report_sink_error(error, sink) -> void:
	if sink is Object and sink.has_method("onError"):
		sink.call("onError", error)


func create_frame_export_queue(options := {}):
	if _closed or rd == null:
		push_error("Noisemaker backend must be set up before creating a frame export queue")
		return null
	var queue := FrameExportQueue.new(RenderingDeviceFrameExport.new(rd), options)
	# The backend tracks queues it handed out so teardown can cancel an ACTIVE
	# export (whose async readback reads a backend-owned render-surface texture)
	# BEFORE those textures are freed here — see close().
	_export_queues.append(queue)
	return queue


# Backend/device ownership contract:
#   - The CONSUMER owns the RenderingDevice: it creates the device, passes it to
#     setup(), and destroys it only after close() returns.
#   - The BACKEND owns every RID it derived from that device: samplers, textures
#     (including ping-pong halves, depth textures, the black texture and mip
#     scratch), the fullscreen vertex buffer/array/format, shaders, and render
#     pipelines. close() releases all of them — and ONLY those: a consumer may
#     inject its own texture into the backend's maps (externally-owned render
#     surface for sink or export submission); it stays the consumer's to free,
#     and teardown leaves it untouched.
#   - Per-pass transients (framebuffers, uniform sets, parameter UBOs) are
#     released by the render call that created them, so the retained handle
#     count stays flat across repeated frames and resizes.
#   - Frame-export queues created by this backend are cancelled (their pending
#     async readbacks abandoned) at teardown, before the textures they read are
#     freed; consumers may also close a queue early via its own close().
func close(options := {}) -> void:
	if _closed:
		return
	_closed = true
	# Cancel active frame exports FIRST: each queue closes with backendLost so
	# its in-flight async readback of a backend texture is abandoned before the
	# texture below is destroyed (queue slots own byte buffers only — the source
	# textures always stayed backend-owned).
	for queue in _export_queues:
		if queue is Object and queue.has_method("close"):
			queue.call("close", {"backendLost": true})
	_export_queues.clear()
	if rd != null:
		# Free in dependency order (RenderingDevice auto-frees dependents when
		# their owner is released): pipelines before their shaders, shaders
		# before textures/samplers, so no RID is freed twice. Textures go
		# through the ownership gate: only textures this backend allocated are
		# released; consumer-injected textures stay the consumer's to free.
		var free_rid := func(rid: RID) -> void:
			if rid.is_valid():
				rd.free_rid(rid)
		var free_owned := func(rid: RID) -> void:
			_free_owned(rid)
		release_unique_rids(_pipelines, free_rid)
		release_unique_rids(_mip_pipelines, free_rid)
		release_unique_rids(_shaders, free_rid)
		release_unique_rids(_textures, free_owned)
		release_unique_rids(_depth_textures, free_owned)
		release_unique_rids(_mip_scratch, free_owned)
		# Samplers, the black texture, and the fullscreen vertex array chain
		# (array, buffer, format).
		for rid in [_sampler, _mip_sampler, _black_tex, _varr, _vbuf, _vfmt]:
			if rid is RID and rid.is_valid():
				rd.free_rid(rid)
	# Drop every cache map so no stale handle record survives teardown.
	_textures.clear()
	_external_texture_ids.clear()
	_depth_textures.clear()
	_tex_dims.clear()
	_tex_fmt.clear()
	_tex_mip.clear()
	_mip_targets.clear()
	_mip_scratch.clear()
	_mip_pipelines.clear()
	_shaders.clear()
	_pipelines.clear()
	_surfaces.clear()
	_frame_read.clear()
	_frame_write.clear()
	_pingpong.clear()
	_texture_aliases.clear()
	_samplers.clear()
	_sampler = RID()
	_mip_sampler = RID()
	_black_tex = RID()
	_varr = RID()
	_vbuf = RID()
	_mip_shader = RID()
	_owned_textures.clear()
	_active_texture_ids.clear()
	sink_manager.close(options)

# Runtime-fed 128-sample audio buffers used by synth/scope and synth/spectrum. Callers may
# update either side independently by passing an empty array for the side to preserve.
func set_audio_samples(waveform, spectrum) -> void:
	_ensure_audio_storage()
	if waveform.size() > 0:
		_audio_waveform.fill(0.5)
		for i in range(min(128, waveform.size())):
			_audio_waveform[i] = float(waveform[i])
	if spectrum.size() > 0:
		_audio_spectrum.fill(0.0)
		for i in range(min(128, spectrum.size())):
			_audio_spectrum[i] = float(spectrum[i])

func set_midi_state(state) -> void:
	_midi_state = state

func set_audio_state(state) -> void:
	_audio_state = state

func _ensure_audio_storage() -> void:
	if _audio_waveform.size() != 128:
		_audio_waveform.resize(128)
		_audio_waveform.fill(0.5)
	if _audio_spectrum.size() != 128:
		_audio_spectrum.resize(128)
		_audio_spectrum.fill(0.0)

# --- textures -------------------------------------------------------------

# Record a historically-silent fallback as a structured diagnostic (mirror of
# the reference's recording in backends/diagnostics.js DiagnosticCollector,
# upstream e24c844f8dad). The push_warning is new, rendering-neutral surfacing
# (the silent fallback paths previously printed nothing); it is deduplicated per
# key so per-frame rendering cannot grow it unboundedly, matching the reference's
# deduplicated console path. The structured record is recorded once per key on
# the ShaderDiagnostics collector.
func _record_fallback(code: String, dedupe_key: String, warning: String, record: Dictionary) -> void:
	if _warned_fallback_keys.has(dedupe_key):
		return
	_warned_fallback_keys[dedupe_key] = true
	push_warning(warning)
	var full: Dictionary = {
		"code": code,
		"backend": "renderingdevice",
	}
	for key in record:
		full[key] = record[key]
	_shader_diag.add_record(full)

func _data_format(fmt: String) -> int:
	match fmt:
		"rgba32f", "rgba32float":
			return RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT
		"rgba16f", "rgba16float":
			# The port's canonical default format (compiler/graph/orchestrator.gd
			# default, authored in many effect JSONs, passed explicitly throughout
			# this file) is a resolved format: it records nothing, like the
			# reference's resolved early-return before the record path.
			return RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT
		"rgba8", "rgba8unorm":
			return RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM
		_:
			# Unknown formats keep the historical silent rgba16f fallback (no
			# new rejection of previously accepted input), but surface it as a
			# structured diagnostic instead of pure silence.
			_record_fallback(
				ShaderDiagnostics.DIAGNOSTIC_CODES["UNKNOWN_FORMAT_FALLBACK"],
				"format|" + fmt,
				"[nm_backend] Unknown texture format '" + fmt + "'; falling back to rgba16f",
				{"stage": "texture-create", "format": fmt, "fallback": "rgba16f"})
			return RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT

func _probe_color_bytes_per_sample() -> int:
	var rgba32f := RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT
	var rgba16f := RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT
	var combinations := [
		{"bytes": 64, "formats": [rgba32f, rgba32f, rgba32f, rgba32f]},
		{"bytes": 48, "formats": [rgba32f, rgba32f, rgba32f]},
		{"bytes": 40, "formats": [rgba32f, rgba32f, rgba16f]},
		{"bytes": 32, "formats": [rgba32f, rgba16f, rgba16f]},
	]
	for combination in combinations:
		var textures := []
		var supported := true
		for format in combination["formats"]:
			var usage := RenderingDevice.TEXTURE_USAGE_COLOR_ATTACHMENT_BIT
			if not rd.texture_is_format_supported_for_usage(format, usage):
				supported = false
				break
			var texture_format := RDTextureFormat.new()
			texture_format.width = 2
			texture_format.height = 2
			texture_format.format = format
			texture_format.usage_bits = usage
			var texture := rd.texture_create(texture_format, RDTextureView.new())
			if not texture.is_valid():
				supported = false
				break
			textures.append(texture)
		var framebuffer := RID()
		if supported:
			framebuffer = rd.framebuffer_create(textures)
		var valid := framebuffer.is_valid() and rd.framebuffer_is_valid(framebuffer)
		if framebuffer.is_valid():
			rd.free_rid(framebuffer)
		for texture in textures:
			if texture.is_valid():
				rd.free_rid(texture)
		if valid:
			return int(combination["bytes"])
	return 16

func _is_volume_size_uniform(name: String) -> bool:
	return name == "volumeSize" or name.begins_with("volumeSize_chain_") \
		or name.begins_with("volumeSize_node_")

func _clamp_volume_size(value, max_texture_size: int):
	if (typeof(value) != TYPE_INT and typeof(value) != TYPE_FLOAT) \
			or max_texture_size <= 0 or float(value) * float(value) <= max_texture_size:
		return value
	# Grow from the smallest power of two and let the square texel budget decide.
	# Starting at 16 assumed every device admits 16*16 texels; a limit below 256
	# then returned 16 anyway and handed the atlas a size it cannot allocate.
	var clamped := 1
	while clamped * 2 <= float(value) and (clamped * 2) * (clamped * 2) <= max_texture_size:
		clamped *= 2
	return clamped

func _clamp_graph_volume_sizes(graph: Dictionary, max_texture_size: int) -> void:
	if max_texture_size <= 0:
		return
	for pass_data in graph.get("passes", []):
		var uniforms: Dictionary = pass_data.get("uniforms", {})
		for name in uniforms:
			if _is_volume_size_uniform(str(name)):
				uniforms[name] = _clamp_volume_size(uniforms[name], max_texture_size)

func _mrt_format_bytes(format: String) -> int:
	match format:
		"rgba32f", "rgba32float":
			return 16
		"rgba8", "rgba8unorm":
			return 4
		_:
			return 8

func _apply_mrt_format_budget(graph: Dictionary, max_color_bytes_per_sample: int) -> void:
	if max_color_bytes_per_sample <= 0:
		return
	var textures: Dictionary = graph.get("textures", {})
	for pass_data in graph.get("passes", []):
		var outputs: Dictionary = pass_data.get("outputs", {})
		if outputs.size() <= 1:
			continue
		var texture_ids := outputs.values()
		var total := 0
		for texture_id in texture_ids:
			var spec: Dictionary = textures.get(str(texture_id), {})
			total += _mrt_format_bytes(str(spec.get("format", "rgba16f")))
		if total <= max_color_bytes_per_sample:
			continue
		for index in range(texture_ids.size() - 1, -1, -1):
			if total <= max_color_bytes_per_sample:
				break
			var texture_id := str(texture_ids[index])
			if not textures.has(texture_id):
				continue
			var spec: Dictionary = textures[texture_id]
			var format := str(spec.get("format", "rgba16f"))
			if format == "rgba32f" or format == "rgba32float":
				spec["format"] = "rgba16f"
				textures[texture_id] = spec
				total -= 8

func _make_tex(w: int, h: int, fmt: int, mip_levels: int = 1) -> RID:
	var tf := RDTextureFormat.new()
	tf.width = w
	tf.height = h
	tf.format = fmt
	tf.mipmaps = mip_levels
	tf.usage_bits = RenderingDevice.TEXTURE_USAGE_COLOR_ATTACHMENT_BIT \
		| RenderingDevice.TEXTURE_USAGE_CAN_COPY_FROM_BIT \
		| RenderingDevice.TEXTURE_USAGE_CAN_COPY_TO_BIT \
		| RenderingDevice.TEXTURE_USAGE_SAMPLING_BIT
	var rid := rd.texture_create(tf, RDTextureView.new())
	# Zero-init (matches the reference's null-data textures). Deterministic first-frame
	# read for feedback/state surfaces; harmless for transients (fully overwritten).
	rd.texture_clear(rid, Color(0, 0, 0, 0), 0, mip_levels, 0, 1)
	_owned_textures[rid] = true
	return rid

# Full mip chain length for a 2D texture dimension pair (reference mipLevelCount,
# webgpu.js: Math.max(1, Math.floor(Math.log2(maxDim)) + 1)). Counted by integer
# halving instead of a float log ratio, which can land just under the integer for
# power-of-two sizes and produce a one-level-short chain.
static func _mip_level_count(w: int, h: int) -> int:
	var d := max(1, max(w, h))
	var count := 1
	while d > 1:
		d = d >> 1
		count += 1
	return count

# Size (>= 1) of one mip level for a dimension (reference mipLevelSize).
static func _mip_level_size(dim: int, level: int) -> int:
	return max(1, int(floor(float(dim) / pow(2.0, level))))

func _make_sampled_float_tex(w: int, h: int, values: PackedFloat32Array) -> RID:
	var tf := RDTextureFormat.new()
	tf.width = w
	tf.height = h
	tf.format = RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT
	tf.usage_bits = RenderingDevice.TEXTURE_USAGE_SAMPLING_BIT
	var rid := rd.texture_create(tf, RDTextureView.new(), [values.to_byte_array()])
	_owned_textures[rid] = true
	return rid

func upload_external_texture(tex_id: String, source: Image, flip_y: bool = true) -> bool:
	if source == null or source.is_empty() or tex_id.is_empty():
		return false
	var image := source.duplicate() as Image
	image.convert(Image.FORMAT_RGBA8)
	if flip_y:
		image.flip_y()
	var tf := RDTextureFormat.new()
	tf.width = image.get_width()
	tf.height = image.get_height()
	tf.format = RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM
	tf.usage_bits = RenderingDevice.TEXTURE_USAGE_SAMPLING_BIT
	var rid := rd.texture_create(tf, RDTextureView.new(), [image.get_data()])
	if not rid.is_valid():
		return false
	if _textures.has(tex_id):
		_free_owned(_record_rid(_textures[tex_id]))
	_textures[tex_id] = rid
	_external_texture_ids[tex_id] = true
	_owned_textures[rid] = true
	_tex_dims[tex_id] = image.get_size()
	_tex_fmt[tex_id] = tf.format
	_tex_mip[tex_id] = 1
	return true

func _depth_texture(size: Vector2i) -> RID:
	if _depth_textures.has(size):
		return _depth_textures[size]
	var tf := RDTextureFormat.new()
	tf.width = size.x
	tf.height = size.y
	tf.format = RenderingDevice.DATA_FORMAT_D32_SFLOAT
	tf.usage_bits = RenderingDevice.TEXTURE_USAGE_DEPTH_STENCIL_ATTACHMENT_BIT
	var texture := rd.texture_create(tf, RDTextureView.new())
	_depth_textures[size] = texture
	_owned_textures[texture] = true
	return texture

func _ensure_default_mesh_texture(tex_id: String) -> bool:
	var base_id := tex_id.get_slice("_chain_", 0).get_slice("_id_", 0)
	if base_id != "global_mesh0_positions" and base_id != "global_mesh0_normals":
		return false
	if not _textures.has(tex_id):
		var values: PackedFloat32Array
		if base_id.ends_with("_positions"):
			values = PackedFloat32Array([
				-0.6, -0.5, 0.0, 1.0,
				 0.6, -0.5, 0.0, 1.0,
				 0.0,  0.6, 0.0, 1.0,
			])
		else:
			values = PackedFloat32Array([
				0.0, 0.0, 1.0, 0.0,
				0.0, 0.0, 1.0, 0.0,
				0.0, 0.0, 1.0, 0.0,
			])
		_textures[tex_id] = _make_sampled_float_tex(3, 1, values)
	_tex_dims[tex_id] = Vector2i(3, 1)
	_tex_fmt[tex_id] = RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT
	return true

func _resolve_dim(d, screen_size: int, uniforms: Dictionary = {}, min_dim: int = 1) -> int:
	# Subset of reference/04 §9 resolveDimension. number | "screen"/"auto"/
	# "input"/"resolution" | "N%" | {screenDivide,default} | {scale,clamp} |
	# {param,paramDefault}. True per-pass "input" sizing is staged; at top level
	# the input is screen-sized so "input" == screen. "resolution" is a
	# validator-accepted keyword (reference DIM_KEYWORDS) whose historical
	# resolution is the screen dimension (upstream e24c844f8dad / a0e9bbff).
	# PARITY: screenDivide uses ROUND; param/scale use FLOOR (§9). Divisor/param values come
	# from the merged pass uniforms (e.g. zoom_chain_0).
	if typeof(d) == TYPE_FLOAT or typeof(d) == TYPE_INT:
		return max(min_dim, int(d))
	if typeof(d) == TYPE_STRING:
		var s := str(d)
		if s == "screen" or s == "auto" or s == "input" or s == "resolution":
			return screen_size
		if s.ends_with("%"):
			return max(min_dim, int(floor(screen_size * s.substr(0, s.length() - 1).to_float() / 100.0)))
	if typeof(d) == TYPE_DICTIONARY:
		if d.has("screenDivide"):
			var key := str(d["screenDivide"])
			var div = uniforms[key] if uniforms.has(key) else d.get("default", 1)
			# Func wrappers and other nonnumeric authored values are not
			# evaluated by the runtime; fall back to the spec's numeric default
			# so the divisor is never a nonnumeric value (reference
			# pipeline.js resolveDimension).
			if not _finite_number(div):
				div = d.get("default", 1)
			if div == null or float(div) == 0.0:
				div = d.get("default", 1)
			return max(min_dim, int(round(screen_size / float(div))))
		if d.has("scale"):
			var c := int(floor(screen_size * float(d["scale"])))
			if d.has("clamp"):
				var cl: Dictionary = d["clamp"]
				if cl.has("min"):
					c = max(c, int(cl["min"]))
				if cl.has("max"):
					c = min(c, int(cl["max"]))
			return max(min_dim, c)
		if d.has("param"):
			var pk := str(d["param"])
			var has_param := uniforms.has(pk) and uniforms[pk] != null
			var val = uniforms[pk] if has_param else d.get("paramDefault", 64)
			var has_transform: bool = d.has("multiply") or d.has("power")
			if d.has("multiply"):
				val = float(val) * float(d["multiply"])
			if d.has("power"):
				val = pow(float(val), float(d["power"]))
			# A transformed dimension's `default` is already the final resolved size
			# (for example volumeSize² defaults to 4096), not the base to transform.
			if has_transform and not has_param and d.has("default"):
				val = d["default"]
			# Func wrappers and other nonnumeric authored values are not
			# evaluated by the runtime. Use the texture spec's existing numeric
			# default so backends never allocate a NaN size (reference
			# pipeline.js resolveDimension).
			if not _finite_number(val):
				if d.has("default"):
					val = d["default"]
				else:
					val = d.get("paramDefault", 64)
					if d.has("multiply"):
						val = float(val) * float(d["multiply"])
					if d.has("power"):
						val = pow(float(val), float(d["power"]))
			return max(min_dim, int(floor(float(val))))
	# Unknown dimension forms keep the historical screen-size fallback (no new
	# rejection of previously accepted input), but surface it as a structured
	# diagnostic instead of pure silence. An absent spec is a default, not an
	# unknown form (the callers default to "screen" before this runs).
	if d != null:
		var key: String = var_to_str(d)
		_record_fallback(
			ShaderDiagnostics.DIAGNOSTIC_CODES["DIMENSION_FALLBACK"],
			"dimension|" + key,
			"[nm_backend] Unknown dimension spec %s; falling back to screen size" % key,
			{"stage": "dimension", "spec": key, "fallback": "screen"})
	return screen_size

# Port of reference Pipeline.resolvePassViewport (upstream 96f336c6): resolve an
# authored pass viewport spec to {x, y, w, h} numbers. An already-numeric
# x/y/w/h spec passes through unchanged (legacy contract for manually
# constructed graph passes). Origins coalesce missing/null to 0 and resolve
# with a 0 minimum; sizes keep the 1 minimum and default to the pipeline
# dimensions. Resolution uses the pass's current uniforms so param-driven
# viewports track the frame's uniform values.
func resolve_pass_viewport(spec: Dictionary, width: int, height: int,
		uniforms: Dictionary) -> Dictionary:
	var sx = spec.get("x")
	var sy = spec.get("y")
	var sw = spec.get("w")
	var sh = spec.get("h")
	if _finite_number(sx) and _finite_number(sy) and _finite_number(sw) and _finite_number(sh):
		return {"x": sx, "y": sy, "w": sw, "h": sh}
	var wspec = sw if sw != null else spec.get("width")
	var hspec = sh if sh != null else spec.get("height")
	return {
		"x": _resolve_dim(0 if sx == null else sx, width, uniforms, 0),
		"y": _resolve_dim(0 if sy == null else sy, height, uniforms, 0),
		"w": width if wspec == null else _resolve_dim(wspec, width, uniforms),
		"h": height if hspec == null else _resolve_dim(hspec, height, uniforms),
	}

func set_program_seed(seed_value: int) -> void:
	_program_seed = seed_value

func _is_legacy_1x_active() -> bool:
	return _active_legacy_1x or not _override_shaders_dir.is_empty()

func _apply_graph_state(graph: Dictionary) -> void:
	_active_legacy_1x = _is_legacy_1x_graph(graph)
	_program_seed = int(graph.get("seed", 0))

func _frame_state() -> Dictionary:
	var full := _tile_full_resolution if _tile_full_resolution != Vector2i.ZERO else screen
	# Under tiling the aspect ratio follows the full image, like fullResolution
	# and invFullResolution (reference pipeline.js getUniforms).
	var aspect := float(full.x) / float(full.y) if full.y != 0 else 1.0
	var aspect_inv := 1.0 / aspect if aspect != 0.0 else 1.0
	var inv_w := 1.0 / float(full.x) if full.x != 0 else 1.0
	var inv_h := 1.0 / float(full.y) if full.y != 0 else 1.0
	return {
		"time": _time,
		"deltaTime": _delta_time,
		"frame": _frame_index,
		"renderScale": _render_scale,
		"aspectRatio": aspect,
		"aspectInv": aspect_inv,
		"resolution": [float(screen.x), float(screen.y)],
		"fullResolution": [float(full.x), float(full.y)],
		"tileOffset": [_tile_offset.x, _tile_offset.y],
		"invFullResolution": [inv_w, inv_h],
		"seed": _program_seed,
	}

static func _is_stored_frame_function(value) -> bool:
	if not (value is Dictionary):
		return false
	var ast = value.get("_ast")
	if not (ast is Dictionary):
		return false
	var kind := str(ast.get("type", ""))
	return kind == "Func" or kind == "Ident"

func is_runtime_integer_function(value, spec, graph = null) -> bool:
	if not (spec is Dictionary) or str(spec.get("type", "")) != "int":
		return false
	if not _is_stored_frame_function(value):
		return false
	var legacy := _is_legacy_1x_graph(graph) if graph is Dictionary else _is_legacy_1x_active()
	return not legacy

static func _sizes_texture(p: Dictionary, name: String) -> bool:
	var scoped = p.get("scopedParams")
	if scoped is Dictionary and scoped.has(name):
		return true
	if name == "stateSize" and bool(p.get("inheritsStateSize", false)):
		return true
	if name == "volumeSize" and bool(p.get("inheritsVolumeSize", false)):
		return true
	return false

func _evaluate_frame_function(value: Dictionary) -> Dictionary:
	var ast: Dictionary = value["_ast"]
	var ast_type := str(ast.get("type", ""))
	var state := _frame_state()
	if ast_type == "Ident":
		var key := str(ast.get("name", ""))
		if state.has(key):
			return {"ok": true, "value": state[key], "error": ""}
		return {"ok": false, "value": null, "error": "Frame state does not hold '%s'" % key}
	if ast_type == "Func":
		return FuncExpr.evaluate(str(ast.get("src", "")), state)
	return {"ok": false, "value": null, "error": "Unsupported frame function AST '%s'" % ast_type}

func resolve_pass_uniforms(p: Dictionary) -> Dictionary:
	return _resolved_pass_uniforms(p)

func _resolved_pass_uniforms(p: Dictionary) -> Dictionary:
	var pass_u: Dictionary = p.get("uniforms", {})
	if pass_u.is_empty():
		return {}
	var uniform_specs: Dictionary = p.get("uniformSpecs", {})
	var resolved := {}
	var first_err := ""
	for k in pass_u:
		var sizes_texture := _sizes_texture(p, str(k))
		resolved[k] = resolve_uniform_value(pass_u[k], _time, uniform_specs.get(k), not sizes_texture)
		if first_err.is_empty() and not last_resolve_error.is_empty():
			first_err = last_resolve_error
	last_resolve_error = first_err
	return resolved

func _set_program_camera(camera) -> void:
	var next: Dictionary = camera if camera is Dictionary else {}
	if next == _program_camera:
		return
	_program_camera = next.duplicate(true)
	_camera_state = ProgramCamera.literal_fields(_program_camera)
	_camera_state_time = NAN

# The program camera at the current render time. Each bound field selects within its
# CAMERA_FIELDS range, as an effect parameter's binding does; the candidate is used only when
# it is a valid camera, and otherwise the camera stays as it was.
func _current_camera() -> Dictionary:
	var bound: Array = _program_camera.get("bound", []) if _program_camera.get("bound") is Array else []
	if bound.is_empty() or _camera_state_time == _time:
		return _camera_state
	var candidate := _camera_state.duplicate(true)
	var fields: Dictionary = _program_camera.get("fields", {})
	for name in bound:
		var spec: Array = ProgramCamera.CAMERA_FIELDS[name]
		var value_range := {"min": spec[2], "max": spec[3]}
		var value = fields.get(name)
		if value is Array:
			var out: Array = []
			for component in value:
				out.push_back(_evaluate_automation(component, _time, value_range) if _is_automation_value(component) else component)
			candidate[name] = out
		else:
			candidate[name] = _evaluate_automation(value, _time, value_range)
	_camera_state_time = _time
	if ProgramCamera.is_valid_state(candidate):
		_camera_state = candidate
	return _camera_state

# Port of reference Pipeline.resolveGraphTextureSizeFunctions (upstream
# 237813c5): evaluate function-valued integer texture-sizing parameters once
# at allocation, so the texture dimensions and every pass uniform (including
# passes that inherit the size) share that single integer. Runs from
# allocate_textures() before _clamp_graph_volume_sizes() so cold init, resize
# and graph swap all resolve and clamp before any texture allocates. One
# scoped name resolves once and is reused by every pass scoped to it. A
# result that is not finite, or outside the exact f32 integer range, raises
# an error and leaves that parameter unresolved (reference RangeError).
func _resolve_graph_texture_size_functions(graph: Dictionary) -> void:
	var passes: Array = graph.get("passes", [])
	if passes.is_empty():
		return
	var resolved_by_scope: Dictionary = {}
	for pass_data in passes:
		if not (pass_data is Dictionary):
			continue
		var uniforms: Dictionary = pass_data.get("uniforms", {})
		var scoped_params = pass_data.get("scopedParams")
		if uniforms.is_empty() or not (scoped_params is Dictionary) or scoped_params.is_empty():
			continue
		var uniform_specs: Dictionary = pass_data.get("uniformSpecs", {})
		for name in scoped_params:
			var scoped_name := str(scoped_params[name])
			if scoped_name.is_empty():
				continue
			if str(name) == "volumeSize" and bool(pass_data.get("inheritsVolumeSize", false)):
				continue
			if str(name) == "stateSize" and bool(pass_data.get("inheritsStateSize", false)):
				continue
			if not uniforms.has(name):
				continue
			var value = uniforms[name]
			var spec = uniform_specs.get(name)
			if not is_runtime_integer_function(value, spec, graph):
				continue
			if resolved_by_scope.has(scoped_name):
				var resolved = resolved_by_scope[scoped_name]
				uniforms[name] = resolved
				uniforms[scoped_name] = resolved
				continue
			var eval_res := _evaluate_frame_function(value)
			if not eval_res["ok"]:
				last_resolve_error = "Runtime integer function failed: %s" % str(eval_res["error"])
				push_error(last_resolve_error)
				continue
			var raw = eval_res["value"]
			var spec_dict: Dictionary = spec if spec is Dictionary else {}
			var coerced := DiscreteInt.coerce_discrete_int(
				raw, spec_dict.get("min"), spec_dict.get("max"), true)
			if not coerced["ok"]:
				last_resolve_error = "Automation value for integer parameter must be finite and within |round(value)| < 2^24 (got %s)" % str(raw)
				push_error(last_resolve_error)
				continue
			uniforms[name] = coerced["value"]
			uniforms[scoped_name] = coerced["value"]
			_broadcast_chain_scoped_param(graph, pass_data, str(name), scoped_name)
			resolved_by_scope[scoped_name] = uniforms[name]

# Port of reference Pipeline.broadcastChainScopedParam for allocation-time
# texture sizing (upstream 237813c5): push a resolved size to every other
# pass that carries the scoped uniform, and to the unscoped uniform of the
# passes that inherit it. Device volume clamping happens later in
# allocate_textures (_clamp_graph_volume_sizes), where the reference clamps
# in clampGraphVolumeSizes after resolveGraphTextureSizeFunctions.
func _broadcast_chain_scoped_param(graph: Dictionary, source_pass: Dictionary,
		uniform_name: String, scoped_name: String) -> void:
	var source_uniforms: Dictionary = source_pass.get("uniforms", {})
	if not source_uniforms.has(uniform_name):
		return
	var value = source_uniforms[uniform_name]
	for other_pass in graph.get("passes", []):
		if not (other_pass is Dictionary) or other_pass == source_pass:
			continue
		var other_uniforms: Dictionary = other_pass.get("uniforms", {})
		if other_uniforms.is_empty() or not other_uniforms.has(scoped_name):
			continue
		other_uniforms[scoped_name] = value
		if ((uniform_name == "volumeSize" and bool(other_pass.get("inheritsVolumeSize", false))) \
				or (uniform_name == "stateSize" and bool(other_pass.get("inheritsStateSize", false)))) \
				and other_uniforms.has(uniform_name):
			other_uniforms[uniform_name] = value

func allocate_textures(graph: Dictionary) -> void:
	_apply_graph_state(graph)
	_set_program_camera(graph.get("camera"))
	# Snapshot the previous graph's owned texture ids BEFORE any map is
	# cleared: after this graph's allocation, everything it leaves behind is
	# reclaimed (reference swapGraph's pre-swap snapshot, upstream 4478591d).
	var previous_texture_ids: Dictionary = _active_texture_ids
	# Resolve function-valued texture-sizing parameters once at allocation
	# before device volume clamping or any texture dimension reads them
	# (reference Pipeline.createSurfaces -> resolveGraphTextureSizeFunctions,
	# upstream 237813c5).
	_resolve_graph_texture_size_functions(graph)
	_clamp_graph_volume_sizes(graph, _max_texture_size_2d)
	_apply_mrt_format_budget(graph, _max_color_bytes_per_sample)
	var previous_surfaces := _surfaces
	_surfaces = {}
	_feedback_persist.clear()
	_frame_read.clear()
	_frame_write.clear()
	_pingpong.clear()
	var merged := _merge_uniforms(graph)
	var pp := _pingpong_surfaces(graph)
	# Rebuild the pooling plan from the analyzer's allocation map. Must run
	# after _apply_mrt_format_budget() so demoted formats are seen here
	# (reference pipeline.js recreateTextures -> buildTexturePoolingPlan).
	var texs: Dictionary = graph.get("textures", {})
	var previous_aliases: Dictionary = _texture_aliases
	_texture_aliases = {}
	if texture_pooling:
		_texture_aliases = build_texture_pooling_plan(
			graph.get("allocations", {}), texs, graph.get("passes", []))
	_release_regrouped_textures(previous_aliases, _texture_aliases)
	# Prior allocation state, snapshotted BEFORE the maps are cleared: the
	# "matching allocation, preserve it" decision (reference createSurfaces /
	# recreateTextures) and persistent-content resampling compare against what
	# this texture previously had, even across render() re-invocations.
	var prev_dims: Dictionary = _tex_dims.duplicate()
	var prev_fmt: Dictionary = _tex_fmt.duplicate()
	var prev_mip: Dictionary = _tex_mip.duplicate()
	_tex_dims.clear()
	_tex_fmt.clear()
	_tex_mip.clear()
	_mip_targets.clear()
	for tex_id in texs:
		var spec: Dictionary = texs[tex_id]
		if _external_texture_ids.has(tex_id) and _textures.has(tex_id):
			_tex_dims[tex_id] = prev_dims[tex_id]
			_tex_fmt[tex_id] = prev_fmt[tex_id]
			_tex_mip[tex_id] = 1
			continue
		var w := _resolve_dim(spec.get("width", "screen"), screen.x, merged)
		var h := _resolve_dim(spec.get("height", "screen"), screen.y, merged)
		var fmt := _data_format(str(spec.get("format", "rgba16f")))
		var prior_dims: Vector2i = prev_dims.get(tex_id, Vector2i())
		_tex_dims[tex_id] = Vector2i(w, h)
		_tex_fmt[tex_id] = fmt
		if pp.has(tex_id):
			var levels := _mip_levels_for(spec, w, h)
			if _reuse_pingpong(tex_id, levels, previous_surfaces, prev_dims, prev_fmt, prev_mip):
				continue
			# Persistent global surfaces preserve contents across recreation
			# (reference Pipeline.createSurfaces -> recreateTexturePreserving on
			# BOTH halves). Prior half RIDs are captured before the allocation
			# replaces them; _alloc_pingpong resamples old -> new when opted in.
			var persistent_pp: bool = spec.get("persistent", false) == true and not spec.get("is3D", false)
			var prior_read: RID = _record_rid(_textures.get(tex_id + "_read", RID()))
			var prior_write: RID = _record_rid(_textures.get(tex_id + "_write", RID()))
			_alloc_pingpong(tex_id, w, h, fmt, levels, persistent_pp, prior_read, prior_write, prior_dims)
		else:
			var levels := _mip_levels_for(spec, w, h)
			var persistent: bool = spec.get("persistent", false) == true and not spec.get("is3D", false)
			# Pooled secondary member skips its own allocation: the storage
			# texture is created once under the group's primary id and aliased
			# below (_apply_texture_aliases). Reference recreateTextures
			# `const storageId = this._textureAliases.get(texId); if (storageId && storageId !== texId) continue`.
			var storage_id: String = str(_texture_aliases.get(tex_id, ""))
			if storage_id != "" and storage_id != tex_id:
				_tex_mip[tex_id] = 1
				continue
			var existing: RID = _record_rid(_textures.get(tex_id, RID()))
			if levels > 1 and prev_mip.get(tex_id, 1) == levels \
						and prior_dims == Vector2i(w, h) \
						and int(prev_fmt.get(tex_id, fmt)) == fmt and existing.is_valid():
				# Matching allocation: keep the texture (reference createSurfaces
				# "matching allocation, preserve it" / recreateTextures "no change
				# needed"). Only opt-in policies keep state; plain textures are
				# recreated fresh as before (deterministic zero-init).
				pass
			else:
				var new_rid := _make_tex(w, h, fmt, levels)
				if persistent and existing.is_valid() and prior_dims.x > 0:
					# Persistent textures preserve their contents across recreation
					# (reference Pipeline.recreateTexturePreserving): resample the
					# previous contents into the replacement through a NEAREST blit.
					_resample_tex(existing, new_rid, prior_dims, Vector2i(w, h), fmt)
				_textures[tex_id] = new_rid
				# Replaced allocation: release the old backend texture so repeated
				# renders and resizes do not accumulate stale RIDs.
				# Pooled members are exempt: their shared storage RID is released
				# exactly once through _apply_texture_aliases below (or
				# release_regrouped_textures above for a dissolved group); freeing
				# here too would double-free the group's storage.
				if existing.is_valid() and not _texture_aliases.has(tex_id):
					_free_owned(existing)
			_tex_mip[tex_id] = levels
	# Undeclared feedback surfaces (the user surfaces o0..o7 and any other global a
	# pass writes without declaring it in graph.textures) never reach the
	# declaration loop above, so nothing allocated their pair and they used to
	# fall through to _ensure_tex() as ONE flat texture. A read-before-write
	# surface must be double-buffered regardless of declaration (reference
	# Pipeline.createSurfaces: a surface in _feedbackSurfaces gets a read/write
	# pair). Same defaults the undeclared-id fallback uses: screen-sized rgba16f.
	for tex_id in pp:
		if texs.has(tex_id):
			continue
		# A consumer-uploaded surface (upload_external_texture) and the default
		# mesh fixtures keep their own texture: the declared path skips them for
		# the same reason, and double-buffering would discard their contents.
		if _external_texture_ids.has(tex_id) and _textures.has(tex_id):
			continue
		var fixture: String = str(tex_id).get_slice("_chain_", 0).get_slice("_id_", 0)
		if fixture == "global_mesh0_positions" or fixture == "global_mesh0_normals":
			continue
		var pp_dims := default_surface_dims(tex_id, screen)
		var pp_fmt := _data_format("rgba16f")
		_tex_dims[tex_id] = pp_dims
		_tex_fmt[tex_id] = pp_fmt
		if _reuse_pingpong(tex_id, 1, previous_surfaces, prev_dims, prev_fmt, prev_mip):
			continue
		_alloc_pingpong(tex_id, pp_dims.x, pp_dims.y, pp_fmt, 1)
	# Read-before-write surfaces persist their final frame bindings at
	# end-of-frame (reference pipeline.js _feedbackSurfaces: a surface read
	# before its write is cross-frame feedback, while write-then-read scratch
	# never enters this set). _alloc_pingpong registered the bare names.
	for tex_id in pp:
		_feedback_persist[tex_id.substr("global_".length())] = true
	var rs = graph.get("renderSurface", null)
	if rs != null:
		render_surface_tex = "global_" + str(rs)
	# Point every pooled secondary member's map entry at its group's shared
	# storage texture, so pass execution binds the same texture through either
	# id (reference Pipeline.applyTextureAliases). Runs BEFORE the undeclared-id
	# fallback below, so an aliased member (allocation skipped) is already
	# present and _ensure_tex never creates a spurious standalone texture for it.
	_apply_texture_aliases()
	# Any output/input texId not declared in graph.textures (e.g. global_o0/o1, the user
	# surfaces) gets a screen-sized rgba16f flat texture — the reference's o0..o7 are HDR
	# (an rgba8 default clamps intermediates to [0,1] and regressed distortion/focusBlur/
	# rotate/step/thresholdMix, whose o0 carries out-of-[0,1] values the reference preserves).
	# Ping-pong surfaces are already allocated above; _ensure_tex skips them.
	for p in graph.get("passes", []):
		for k in p.get("outputs", {}):
			_ensure_tex(str(p["outputs"][k]))
		for k in p.get("inputs", {}):
			var t := str(p["inputs"][k])
			if t != "none":
				_ensure_tex(t)
	_refresh_mip_targets(graph)
	# The swap's own reclamation (reference swapGraph's success path, upstream
	# 4478591d): programs no pass renders with go first, then everything the
	# swapped-out graph owned that this graph does not.
	_prune_unreferenced_programs(graph)
	var active_texture_ids := _collect_graph_texture_ids(graph)
	_prune_replaced_textures(previous_texture_ids, active_texture_ids)
	_active_texture_ids = active_texture_ids

# Backend texture ids the current graph layout owns: declared texture ids,
# every pass input/output id (the undeclared-id fallback allocates those too),
# the render surface and the read/write halves of every double-buffered
# surface. Pooled members alias ids that are themselves owned ids, so alias
# targets need no separate collection. (Reference Pipeline
# .collectGraphTextureIds, upstream 4478591d.)
func _collect_graph_texture_ids(graph: Dictionary) -> Dictionary:
	var ids := {}
	for tex_id in graph.get("textures", {}):
		ids[str(tex_id)] = true
	for p in graph.get("passes", []):
		for k in p.get("outputs", {}):
			ids[str(p["outputs"][k])] = true
		for k in p.get("inputs", {}):
			var t := str(p["inputs"][k])
			if t != "none":
				ids[t] = true
	var rs = graph.get("renderSurface", null)
	if rs != null:
		ids["global_" + str(rs)] = true
	for bare in _surfaces:
		ids[str(_surfaces[bare]["read"])] = true
		ids[str(_surfaces[bare]["write"])] = true
	return ids

# Reclaim GPU resources the previous graph owned and the current one does not.
# Only ids in previous_texture_ids are candidates, and a texture whose RID is
# shared with a live id (pooled-alias leftovers from the previous plan) drops
# its map entry instead of the shared storage. Runtime-managed textures — the
# depth texture, the black texture, mip scratch — are keyed outside this set
# and are never touched, and the default mesh fixtures survive a swap like the
# reference's mesh surfaces do. (Reference Pipeline.pruneReplacedResources,
# upstream 4478591d.)
func _prune_replaced_textures(previous_texture_ids: Dictionary, active: Dictionary) -> void:
	if previous_texture_ids.is_empty():
		return
	var active_rids := {}
	for tex_id in active:
		var rid: RID = _record_rid(_textures.get(str(tex_id), RID()))
		if rid.is_valid():
			active_rids[rid] = true
	var freed := {}
	for tex_id in previous_texture_ids:
		if active.has(tex_id) or not _textures.has(tex_id):
			continue
		var base_id: String = str(tex_id).get_slice("_chain_", 0)
		if base_id == "global_mesh0_positions" or base_id == "global_mesh0_normals":
			continue
		var rid: RID = _record_rid(_textures[tex_id])
		if not rid.is_valid() or active_rids.has(rid) or freed.has(rid):
			# A live, foreign or already-released shared record: drop only
			# this id's alias entry.
			_textures.erase(tex_id)
			continue
		freed[rid] = true
		_free_owned(rid)
		_textures.erase(tex_id)

# Cache key a pass's compiled program uses; execute_pass derives the same key
# before _get_shader, so pruning references exactly what execution caches.
func _pass_cache_key(p: Dictionary) -> String:
	if str(p.get("passType", "effect")) == "blit":
		return "blit"
	var ns := str(p.get("namespace"))
	var fn := str(p.get("func"))
	var prog := str(p.get("progName", fn))
	return ns + "/" + fn + "/" + prog + _defines_key(p.get("defines", {}))

# Release compiled programs no pass of `graph` renders with. The __mip
# resample shader is a fixed runtime global and survives graph swaps. (Reference
# Pipeline.pruneUnreferencedPrograms + backend releaseProgram, upstream
# 4478591d; the reference's scene_ runtime programs have no port counterpart.)
func _prune_unreferenced_programs(graph: Dictionary) -> void:
	var referenced := {}
	for p in graph.get("passes", []):
		referenced[_pass_cache_key(p)] = true
	for key in _shaders.keys():
		if referenced.has(key) or key == "__mip":
			continue
		# Dependency order (see close()): the program's render pipelines share
		# the shader's cache key prefix and die before their shader, which
		# releaseProgram destroys together with the program's shader modules.
		var prefix: String = str(key) + ":"
		for pkey in _pipelines.keys():
			if str(pkey).begins_with(prefix):
				var pipeline: RID = _record_rid(_pipelines[pkey])
				_pipelines.erase(pkey)
				if pipeline.is_valid():
					rd.free_rid(pipeline)
		var shader: RID = _record_rid(_shaders[key])
		_shaders.erase(key)
		if shader.is_valid():
			rd.free_rid(shader)

# ---- Texture pooling (reference pipeline.js) ----

# Build the pooling plan consumed from the analyzer's physical allocation map
# (graph.allocations). Returns a Dictionary of virtualId -> storageId for every
# poolable texture; members of a physical group share one backend texture
# created under the group's primary (first) member id.
#
# A group is poolable only when every member carries an identical plain 2D
# spec: persistent textures must keep their cross-frame contents, and
# mipmapped/3D textures carry policy state a shared record must not absorb.
# Groups with mismatched dimensions or formats fall back to standalone
# textures.
#
# First-read safety: a member whose first touch in the pass list is an input
# read (or that is sampled by its own producing pass) expects the
# zero-initialized/previous-frame contents a standalone texture would hold, so
# it is never pooled into a slot a group-mate writes earlier in the same
# frame. The same protection excludes textures written by partial/non-clearing
# passes — any explicit `drawMode` (points, billboards, triangles) scatters
# geometry without covering the surface, and `blend` makes the result depend
# on the destination's previous contents. A `viewport` pass that does not
# declare `clear: true` renders into a sub-region: unwritten regions expose
# whatever was there before (a group-mate's content under pooled storage).
# Full clears (`clear: true`, no viewport) overwrite the whole texture and
# stay poolable. (Reference 95743621.)
static func build_texture_pooling_plan(allocations: Dictionary, textures: Dictionary,
		passes: Array) -> Dictionary:
	var aliases := {}
	if allocations.is_empty() or textures.is_empty():
		return aliases

	# First-touch classification from the pass list
	var first_touch_is_write := {}
	var self_sampled := {}
	var partially_written := {}
	for pass_data in passes:
		var inputs := {}
		for k in pass_data.get("inputs", {}):
			inputs[str(pass_data["inputs"][k])] = true
		var outputs: Array = []
		for k in pass_data.get("outputs", {}):
			outputs.append(str(pass_data["outputs"][k]))
		var dm = pass_data.get("drawMode")
		var bl = pass_data.get("blend")
		if _js_truthy(dm) or _js_truthy(bl):
			for tex_id in outputs:
				partially_written[tex_id] = true
		elif pass_data.has("viewport") and not pass_data.get("clear", false):
			for tex_id in outputs:
				partially_written[tex_id] = true
		for tex_id in outputs:
			if not first_touch_is_write.has(tex_id):
				first_touch_is_write[tex_id] = true
			if inputs.has(tex_id):
				self_sampled[tex_id] = true
		for tex_id in inputs:
			if not first_touch_is_write.has(tex_id):
				first_touch_is_write[tex_id] = false

	var groups := {}  # physicalId -> [virtualIds]
	for tex_id in allocations:
		var physical_id = allocations[tex_id]
		if str(physical_id).is_empty() or not textures.has(tex_id):
			continue
		# Global surfaces are double-buffered and never pooled
		if str(tex_id).begins_with("global"):
			continue
		if first_touch_is_write.get(tex_id) == false:
			continue
		if self_sampled.has(tex_id) or partially_written.has(tex_id):
			continue
		if not groups.has(physical_id):
			groups[physical_id] = []
		groups[physical_id].append(tex_id)

	for physical_id in groups:
		var members: Array = groups[physical_id]
		if members.size() < 2:
			continue
		var specs: Array = []
		var poolable := true
		for id in members:
			var spec: Dictionary = textures[id]
			if spec.is_empty() or spec.get("persistent", false) == true \
					or spec.get("mipmaps", false) == true \
					or spec.get("is3D", false) == true:
				poolable = false
				break
			specs.append(spec)
		if not poolable:
			continue
		var signature := _pooling_signature(specs[0])
		var same := true
		for spec in specs:
			if _pooling_signature(spec) != signature:
				same = false
				break
		if not same:
			continue
		var storage_id: String = members[0]
		for member in members:
			aliases[member] = storage_id
	return aliases


# Plain 2D spec signature: raw (width, height, format) values, exactly the
# reference's JSON.stringify([width, height, format]) — raw spec values, not
# resolved dimensions.
static func _pooling_signature(spec: Dictionary) -> String:
	return JSON.stringify([spec.get("width"), spec.get("height"), spec.get("format")])


# JavaScript truthiness for pass fields (`pass.drawMode || pass.blend` in the
# reference): null/false/""/0 are falsy, everything else truthy.
static func _js_truthy(value) -> bool:
	match typeof(value):
		TYPE_NIL, TYPE_BOOL:
			return value != null and value != false
		TYPE_STRING:
			return value != ""
		TYPE_INT, TYPE_FLOAT:
			return value != 0
		_:
			return true


# Destroy backend textures of pooling groups whose membership changed since
# the previous plan, so the recreation loop rebuilds them with the correct
# (standalone or re-grouped) sharing (reference releaseRegroupedTextures).
# Static over an injected textures map + free callable so the RID-sharing
# dedupe logic is testable headless.
static func release_regrouped_textures(textures: Dictionary, previous_aliases: Dictionary,
		next_aliases: Dictionary, free_rid: Callable) -> void:
	if previous_aliases.is_empty():
		return
	var groups := {}  # storage -> [members]
	for member in previous_aliases:
		var storage = previous_aliases[member]
		if not groups.has(storage):
			groups[storage] = []
		groups[storage].append(member)
	# RIDs still owned by an unchanged group must not be freed (RIDs are
	# shared only within one group, so this protects exactly those).
	var protected := {}
	for storage in groups:
		if _group_unchanged(groups[storage], storage, next_aliases):
			for m in groups[storage]:
				var keep: RID = _record_rid(textures.get(m, RID()))
				if keep.is_valid():
					protected[keep] = true
	for storage in groups:
		if _group_unchanged(groups[storage], storage, next_aliases):
			continue
		# Members of one group share a single RID — free each unique RID once.
		var freed := {}
		for m in groups[storage]:
			var rid: RID = _record_rid(textures.get(m, RID()))
			textures.erase(m)
			if rid.is_valid() and not protected.has(rid) and not freed.has(rid):
				freed[rid] = true
				free_rid.call(rid)


func _release_regrouped_textures(previous_aliases: Dictionary, next_aliases: Dictionary) -> void:
	release_regrouped_textures(_textures, previous_aliases, next_aliases,
		func(rid: RID) -> void: _free_owned(rid))


# Coerce a cache-map record to an RID, treating anything else as an invalid RID.
#
# Every lifecycle walk reads records through this: a map value that is not an
# RID (a caller- or consumer-supplied map entry, which the static release
# helpers accept by contract) assigned straight to a typed `RID` raises a
# script error that ABORTS the enclosing function — the walk stops mid-map and
# every live RID after the bad key is stranded, unfreed and still reported by
# tracked_handle_count(). Returning RID() instead keeps the walk whole and
# makes the malformed record drop only its own entry.
static func _record_rid(record) -> RID:
	if record is RID:
		return record
	return RID()


# Free every unique valid RID value in a map exactly once (pooling aliases and
# ping-pong bookkeeping can point several ids at one storage texture) and
# clear the map. Static over an injected map + free callable so the dedupe is
# testable headless.
static func release_unique_rids(records: Dictionary, free_rid: Callable) -> void:
	var freed := {}
	var keys := records.keys()
	for key in keys:
		var rid: RID = _record_rid(records[key])
		records.erase(key)
		if rid.is_valid() and not freed.has(rid):
			freed[rid] = true
			free_rid.call(rid)


# Free `rid` only when THIS backend allocated it: a consumer may inject its own
# texture into the backend's maps (externally-owned render surface for sink or
# export submission — e.g. the frame-export probe's "probe" texture) and stays
# its owner; teardown and allocation-replacement frees must not release it
# (ownership contract). Safe on already-released owned RIDs — the
# ownership record is erased at release.
func _free_owned(rid: RID) -> void:
	if rid.is_valid() and _owned_textures.has(rid):
		_owned_textures.erase(rid)
		rd.free_rid(rid)


# Probe-facing accounting: number of live backend-owned
# RIDs tracked in the cache maps plus the singleton handles. Per-pass
# transients are released by the render call that created them and never
# accumulate here. Lifecycle probes assert this is flat across repeated
# create/render/resize cycles and 0 after close().
func tracked_handle_count() -> int:
	var count := 0
	for map in [_textures, _depth_textures, _mip_scratch, _shaders, _pipelines, _mip_pipelines]:
		for key in map:
			var rid: RID = _record_rid(map[key])
			if rid.is_valid():
				count += 1
	for rid in [_sampler, _mip_sampler, _black_tex, _varr, _vbuf]:
		if rid.is_valid():
			count += 1
	return count


static func _group_unchanged(members: Array, storage, next_aliases: Dictionary) -> bool:
	for m in members:
		if str(next_aliases.get(m, "")) != str(storage):
			return false
	return true


# Point every pooled secondary member's map entry at its group's shared
# storage record, so pass execution binds the same texture through either id
# (reference applyTextureAliases). Static over an injected textures map +
# free callable so the RID-sharing dedupe logic is testable headless.
static func apply_texture_aliases(textures: Dictionary, texture_aliases: Dictionary,
		free_rid: Callable) -> void:
	if texture_aliases.is_empty():
		return
	var freed := {}  # members of one group share records — free each old RID once
	for member in texture_aliases:
		var storage = texture_aliases[member]
		if member == storage:
			continue
		var record: RID = _record_rid(textures.get(storage, RID()))
		if not record.is_valid():
			continue
		var existing: RID = _record_rid(textures.get(member, RID()))
		textures[member] = record
		if existing.is_valid() and existing != record and not freed.has(existing):
			freed[existing] = true
			free_rid.call(existing)


func _apply_texture_aliases() -> void:
	apply_texture_aliases(_textures, _texture_aliases,
		func(rid: RID) -> void: _free_owned(rid))


# Query the actual runtime texture allocation/reuse plan (reference
# getResourcePlan): the analyzer's physical allocation map and the sharing the
# renderer actually materialized — non-global graph textures grouped by
# identical backend texture record.
func get_resource_plan(graph: Dictionary) -> Dictionary:
	var textures: Dictionary = graph.get("textures", {})
	var records := {}  # RID -> {"id": String, "members": Array}
	var order: Array = []
	for tex_id in textures:
		if str(tex_id).begins_with("global"):
			continue
		var record: RID = _record_rid(_textures.get(tex_id, RID()))
		if not record.is_valid():
			continue
		if not records.has(record):
			records[record] = {"id": str(tex_id), "members": []}
			order.append(record)
		records[record]["members"].append(str(tex_id))
	var texture_records: Array = []
	var shared: Array = []
	for record in order:
		var entry: Dictionary = records[record]
		var dims: Vector2i = _tex_dims.get(entry["id"], Vector2i())
		texture_records.append({
			"id": entry["id"],
			"width": dims.x,
			"height": dims.y,
			"virtualTextures": entry["members"],
		})
		if entry["members"].size() > 1:
			shared.append(entry["members"])
	return {
		"pooling": texture_pooling,
		"allocations": graph.get("allocations", {}).duplicate(true),
		"sharedTextures": shared,
		"textures": texture_records,
	}

# A global_<name> surface needs double-buffering ONLY when a pass reads it AT OR BEFORE
# its first write (same-pass read+write, or a prior-frame/feedback read) — i.e. there is a
# read/write hazard. A surface written THEN read in a later pass (a forward dependency, e.g.
# channelCombine reading global_o0 after its blit) is safe with a single flat texture and is
# NOT double-buffered; nor are write-only globals (o0 / the present target). Mirrors the
# _has_feedback condition, per-surface.
func _pingpong_surfaces(graph: Dictionary) -> Dictionary:
	var passes = graph.get("passes", [])
	if not (passes is Array):
		return {}
	var first_write := {}
	for i in passes.size():
		var p = passes[i]
		if not (p is Dictionary):
			continue
		var outs = p.get("outputs", {})
		if not (outs is Dictionary):
			continue
		for k in outs:
			var t := str(outs[k])
			if t.begins_with("global_") and not first_write.has(t):
				first_write[t] = i
	var out := {}
	for i in passes.size():
		var p = passes[i]
		if not (p is Dictionary):
			continue
		var ins = p.get("inputs", {})
		var outs = p.get("outputs", {})
		if not (ins is Dictionary) or not (outs is Dictionary):
			continue
		# (a) Same-pass IN-PLACE read+write (nsPressure Jacobi, nsAdvect): a pass that
		# samples a global surface it ALSO writes is a read-after-write hazard needing a
		# read/write pair, regardless of where the surface's first write lands. Missing this
		# raced the nav pressure/velocity solves into run-to-run nondeterminism (the
		# first-write test below only catches reads AT OR BEFORE the first write).
		var in_set := {}
		for k in ins:
			var t := str(ins[k])
			if t.begins_with("global_"):
				in_set[t] = true
		for k in outs:
			var t := str(outs[k])
			if in_set.has(t):
				out[t] = true
		# (b) Read at-or-before the surface's first write (feedback / same-pass seed hazard).
		for k in ins:
			var t := str(ins[k])
			if t != "none" and t.begins_with("global_") and first_write.has(t) and i <= first_write[t]:
				out[t] = true
	return out

# Pipeline.createSurfaces keeps a complete matching pair in its last frame's
# read/write order. Size and format belong to the parent, mip counts to each half.
func _reuse_pingpong(tex_id: String, levels: int, previous_surfaces: Dictionary,
		prev_dims: Dictionary, prev_fmt: Dictionary, prev_mip: Dictionary) -> bool:
	if prev_dims.get(tex_id) != _tex_dims[tex_id] or prev_fmt.get(tex_id) != _tex_fmt[tex_id]:
		return false
	var bare := tex_id.trim_prefix("global_")
	var prior: Dictionary = previous_surfaces.get(bare, {})
	var read_id: String = prior.get("read", "")
	var write_id: String = prior.get("write", "")
	if prev_mip.get(read_id) != levels or prev_mip.get(write_id) != levels:
		return false
	var read_rid: RID = _record_rid(_textures.get(read_id, RID()))
	var write_rid: RID = _record_rid(_textures.get(write_id, RID()))
	if not read_rid.is_valid() or not write_rid.is_valid() or read_rid == write_rid \
			or not _owned_textures.has(read_rid) or not _owned_textures.has(write_rid):
		return false
	_surfaces[bare] = prior
	_pingpong[tex_id] = bare
	_tex_mip[read_id] = levels
	_tex_mip[write_id] = levels
	return true

func _alloc_pingpong(tex_id: String, w: int, h: int, fmt: int, mip_levels: int = 1,
		persistent: bool = false, prior_read: RID = RID(), prior_write: RID = RID(),
		prior_dims: Vector2i = Vector2i()) -> void:
	var read_key := tex_id + "_read"
	var write_key := tex_id + "_write"
	var old_read: RID = _record_rid(_textures.get(read_key, RID()))
	var old_write: RID = _record_rid(_textures.get(write_key, RID()))
	_textures[read_key] = _make_tex(w, h, fmt, mip_levels)
	_textures[write_key] = _make_tex(w, h, fmt, mip_levels)
	if persistent and prior_dims.x > 0 and prior_read.is_valid() and prior_write.is_valid():
		# Persistent surfaces preserve contents across recreation at a new size
		# (reference Pipeline.recreateTexturePreserving on both halves): NEAREST
		# resample of each old half into its replacement.
		_resample_tex(prior_read, _textures[read_key], prior_dims, Vector2i(w, h), fmt)
		_resample_tex(prior_write, _textures[write_key], prior_dims, Vector2i(w, h), fmt)
	# Replaced halves release their old RIDs once the (optional) resample has
	# consumed them — repeated frames/resizes must not accumulate stale
	# textures. Ping-pong halves are never pooled.
	if old_read.is_valid():
		_free_owned(old_read)
	if old_write.is_valid():
		_free_owned(old_write)
	_tex_mip[read_key] = mip_levels
	_tex_mip[write_key] = mip_levels
	var bare := tex_id.substr("global_".length())
	_surfaces[bare] = {"read": read_key, "write": write_key}
	_pingpong[tex_id] = bare

# The parent graph texId behind a double-buffered half key ("global_x_read" /
# "global_x_write" -> "global_x"). Mip regeneration and dims/format lookups use
# the parent, whose allocation is recorded in _tex_dims/_tex_fmt.
static func _mip_owner_tex(tex_id: String) -> String:
	for suffix in ["_read", "_write"]:
		if tex_id.ends_with(suffix):
			return tex_id.substr(0, tex_id.length() - suffix.length())
	return tex_id

# Base mip level (level 0) dims + data format for a mip target, resolving
# double-buffered half keys through their parent surface. [Vector2i, int]
func _mip_dims_fmt(tex_id: String) -> Array:
	var owner := _mip_owner_tex(tex_id)
	return [
		_tex_dims.get(owner, _tex_dims.get(tex_id, screen)),
		_tex_fmt.get(owner, _tex_fmt.get(tex_id,
			RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT)),
	]

# Mip chain level count a texture spec requests at these resolved dimensions.
# Only 2D textures may opt in (reference validateTextureMap: `mipmaps` is 2D-only).
func _mip_levels_for(spec: Dictionary, w: int, h: int) -> int:
	if spec.get("is3D", false):
		return 1
	return _mip_level_count(w, h) if spec.get("mipmaps", false) == true else 1

# Recompute the list of texture ids whose mip chains regenerate after each frame
# (reference Pipeline.refreshMipTargets): global surfaces map their single graph
# spec to both halves of the double-buffered surface.
func _refresh_mip_targets(graph: Dictionary) -> void:
	_mip_targets.clear()
	var texs: Dictionary = graph.get("textures", {})
	for tex_id in texs:
		var spec: Dictionary = texs[tex_id]
		if spec.get("mipmaps", false) != true or spec.get("is3D", false):
			continue
		if _pingpong.has(tex_id):
			var bare: String = _pingpong[tex_id]
			var s: Dictionary = _surfaces.get(bare, {})
			if s.has("read") and s.has("write"):
				_mip_targets.append(s["read"])
				_mip_targets.append(s["write"])
		else:
			_mip_targets.append(tex_id)

# A failed binding owns no set RID. Release only this draw's transients.
func _create_uniform_set(uniforms: Array, shader: RID, fb: RID, ubo: RID, program: String) -> RID:
	var set0 := rd.uniform_set_create(uniforms, shader, 0)
	if not set0.is_valid():
		var detail := "uniform_set_create failed: " + program
		push_error(detail)
		last_shader_diagnostic = _shader_diag.make({
			"code": ShaderDiagnostics.DIAGNOSTIC_CODES["PIPELINE"],
			"backend": "renderingdevice",
			"stage": "uniform-set",
			"program": program,
			"detail": detail,
		})
		if fb.is_valid():
			rd.free_rid(fb)
		if ubo.is_valid():
			rd.free_rid(ubo)
	return set0

# Render a fullscreen NEAREST resample of `src` (mip level `src_mip`) into `dst`,
# sampling the source pixel center nearest each destination pixel center (mode 0
# = next mip level, mode 1 = scaled persistent-texture recreation; both use the
# same center-nearest pick, matching reference webgpu.js fsMip/fsScale).
func _draw_resample(src: RID, dst: RID, src_dims: Vector2i, dst_dims: Vector2i,
		src_mip: int, mode: int) -> bool:
	var shader: RID = _mip_shader
	if not shader.is_valid():
		shader = _get_shader("__mip", FULLSCREEN_VS, MIP_FS)
		if not shader.is_valid():
			return false
		_mip_shader = shader
	var fb := rd.framebuffer_create([dst])
	var fmt := rd.framebuffer_get_format(fb)
	var pipeline: RID = _record_rid(_mip_pipelines.get(fmt, RID()))
	if not pipeline.is_valid():
		var blend := RDPipelineColorBlendState.new()
		blend.attachments.push_back(RDPipelineColorBlendStateAttachment.new())
		pipeline = rd.render_pipeline_create(shader, fmt, _vfmt,
			RenderingDevice.RENDER_PRIMITIVE_TRIANGLES, RDPipelineRasterizationState.new(),
			RDPipelineMultisampleState.new(), RDPipelineDepthStencilState.new(), blend)
		_mip_pipelines[fmt] = pipeline
	var pbytes := PackedByteArray()
	pbytes.resize(32)
	pbytes.encode_s32(0, src_dims.x)
	pbytes.encode_s32(4, src_dims.y)
	pbytes.encode_s32(8, src_mip)
	pbytes.encode_s32(12, mode)
	pbytes.encode_s32(16, dst_dims.x)
	pbytes.encode_s32(20, dst_dims.y)
	var ubo := rd.uniform_buffer_create(pbytes.size(), pbytes)
	var u0 := RDUniform.new()
	u0.uniform_type = RenderingDevice.UNIFORM_TYPE_SAMPLER_WITH_TEXTURE
	u0.binding = 0
	u0.add_id(_sampler)
	u0.add_id(src)
	var u1 := RDUniform.new()
	u1.uniform_type = RenderingDevice.UNIFORM_TYPE_UNIFORM_BUFFER
	u1.binding = 1
	u1.add_id(ubo)
	var set0 := _create_uniform_set([u0, u1], shader, fb, ubo, "__mip")
	if not set0.is_valid():
		return false
	var dl := rd.draw_list_begin(fb, RenderingDevice.DRAW_CLEAR_COLOR_ALL, PackedColorArray([Color(0, 0, 0, 0)]))
	rd.draw_list_bind_render_pipeline(dl, pipeline)
	rd.draw_list_bind_uniform_set(dl, set0, 0)
	rd.draw_list_bind_vertex_array(dl, _varr)
	rd.draw_list_draw(dl, false, 1)
	rd.draw_list_end()
	# Transients released per draw (see execute_pass).
	rd.free_rid(fb)
	rd.free_rid(set0)
	rd.free_rid(ubo)
	return true

# Scratch texture for one mip-level render, cached per (size, format).
func _scratch_tex(size: Vector2i, fmt: int) -> RID:
	var key := Vector3i(size.x, size.y, fmt)
	var rid: RID = _record_rid(_mip_scratch.get(key, RID()))
	if not rid.is_valid():
		rid = _make_tex(size.x, size.y, fmt, 1)
		_mip_scratch[key] = rid
	return rid

# Copy/resample a source texture into `dst` (level 0) — same dimensions use a
# direct copy, differing dimensions go through the NEAREST scale blit.
func _resample_tex(src: RID, dst: RID, src_dims: Vector2i, dst_dims: Vector2i, fmt: int) -> void:
	if src_dims == dst_dims:
		rd.texture_copy(src, dst, Vector3(0, 0, 0), Vector3(0, 0, 0),
			Vector3(dst_dims.x, dst_dims.y, 1), 0, 0, 0, 0)
	else:
		var tmp := _scratch_tex(dst_dims, fmt)
		if not _draw_resample(src, tmp, src_dims, dst_dims, 0, 1):
			return
		rd.texture_copy(tmp, dst, Vector3(0, 0, 0), Vector3(0, 0, 0),
			Vector3(dst_dims.x, dst_dims.y, 1), 0, 0, 0, 0)

# Regenerate the mip chains of every mipmapped texture from the level-0 contents
# written by this frame's passes (reference backend.generateMipmaps, called before
# endFrame). Each level renders a center-nearest resample of the previous level
# (the NEAREST blit chain both reference backends use) into a scratch texture,
# then copies it into that mip level (RenderingDevice framebuffers
# attach mip 0 only, so the level write goes through texture_copy).
func _generate_mipmaps() -> void:
	if _mip_targets.is_empty():
		return
	for tex_id in _mip_targets:
		var levels: int = _tex_mip.get(tex_id, 1)
		var rid: RID = _record_rid(_textures.get(tex_id, RID()))
		if levels <= 1 or not rid.is_valid():
			continue
		# Double-buffered half keys ("global_x_read"/"_write") have no direct
		# _tex_dims/_tex_fmt entry — resolve through the parent surface so the
		# chain is computed from the graph spec's real dims/format.
		var dims_fmt := _mip_dims_fmt(tex_id)
		var dims: Vector2i = dims_fmt[0]
		var fmt: int = dims_fmt[1]
		for level in range(1, levels):
			var dw := _mip_level_size(dims.x, level)
			var dh := _mip_level_size(dims.y, level)
			var sw := _mip_level_size(dims.x, level - 1)
			var sh := _mip_level_size(dims.y, level - 1)
			var tmp := _scratch_tex(Vector2i(dw, dh), fmt)
			var mode := 0 if sw == dw * 2 and sh == dh * 2 else 1
			if not _draw_resample(rid, tmp, Vector2i(sw, sh), Vector2i(dw, dh), level - 1, mode):
				break
			rd.texture_copy(tmp, rid, Vector3(0, 0, 0), Vector3(0, 0, 0),
				Vector3(dw, dh, 1), 0, level, 0, 0)

# Merge every pass.uniforms (last write wins) — the divisor/param source for sub-resolution
# texture sizing (reference collectDefaultUniforms, §9).
func _merge_uniforms(graph: Dictionary) -> Dictionary:
	var out := {}
	for p in graph.get("passes", []):
		var u: Dictionary = p.get("uniforms", {})
		var specs: Dictionary = p.get("uniformSpecs", {})
		for k in u:
			out[k] = resolve_uniform_value(u[k], _time, specs.get(k), false)
	return out

func _ensure_tex(tex_id: String) -> void:
	if _pingpong.has(tex_id):
		return
	if _ensure_default_mesh_texture(tex_id):
		return
	if not _textures.has(tex_id):
		var f16 := _data_format("rgba16f")
		var dims := default_surface_dims(tex_id, screen)
		_textures[tex_id] = _make_tex(dims.x, dims.y, f16)
		_tex_dims[tex_id] = dims
		_tex_fmt[tex_id] = f16

# Size of a surface the graph does not declare. Unwritten volume surfaces keep the
# reference's native 64x4096 atlas (Pipeline.createSurfaces); write3d declares the
# written ones. Everything else is screen-sized.
static func default_surface_dims(tex_id: String, screen_size: Vector2i) -> Vector2i:
	var name := tex_id.trim_prefix("global_")
	if name.length() == 4 and name.begins_with("vol") and name[3] >= "0" and name[3] <= "7":
		return Vector2i(64, 4096)
	return screen_size

# --- shader assembly ------------------------------------------------------

func _effective_shaders_dir() -> String:
	if not _override_shaders_dir.is_empty():
		return _override_shaders_dir
	var base_dir := addon_dir if not addon_dir.is_empty() else "res://addons/noisemaker"
	return base_dir.path_join("shaders")

func _effective_effects_dir() -> String:
	if not _override_effects_dir.is_empty():
		return _override_effects_dir
	var base_dir := addon_dir if not addon_dir.is_empty() else "res://addons/noisemaker"
	return base_dir.path_join("effects")

func apply_legacy_edition(graph: Dictionary) -> void:
	_apply_graph_state(graph)
	var le = graph.get("legacyEdition")
	var next_shaders := ""
	var next_effects := ""
	if le is Dictionary and not le.is_empty():
		next_shaders = str(le.get("shadersDir", ""))
		next_effects = str(le.get("effectsDir", ""))
	if next_shaders != _override_shaders_dir or next_effects != _override_effects_dir:
		_override_shaders_dir = next_shaders
		_override_effects_dir = next_effects
		_effect_defs.clear()
		_synth_cache.clear()

# Marker lines (GLSL comments) around each expanded shared include, so
# _inject_after_version can keep the injected parameter macros out of it.
const SHARED_INCLUDE_BEGIN := "//@nm-shared-include-begin"
const SHARED_INCLUDE_END := "//@nm-shared-include-end"

func _resolve_includes(src: String) -> String:
	var marked := PackedStringArray()
	for line in src.split("\n"):
		var code := line.strip_edges()
		if code.begins_with("#include") and code.contains("\"shared/"):
			marked.append(SHARED_INCLUDE_BEGIN)
			marked.append(line)
			marked.append(SHARED_INCLUDE_END)
		else:
			marked.append(line)
	var expanded := NMHash.expand_glsl_includes("\n".join(marked), _effective_shaders_dir(), true)
	if not expanded["ok"]:
		push_error("shader include error: " + str(expanded["error"]))
		return ""
	return str(expanded["source"])

# Insert text right after the #version line (defines/UBO decl must precede use).
# A shared include (shared/*.glsl) is reference source with its own identifiers:
# hash.glsl names a parameter `seed`, which a no-layout effect's injected
# `#define seed data[n].c` would rewrite. Each injected macro that a shared
# include's body uses is undefined before that body and defined again after it.
func _inject_after_version(src: String, inject: String) -> String:
	if inject == "":
		return src
	var macros := {}
	for define_line in inject.split("\n"):
		if define_line.begins_with("#define "):
			var parts := define_line.substr(8).strip_edges().split(" ", false)
			if parts.size() > 0:
				macros[parts[0]] = define_line
	var out := ""
	var injected := false
	var region := PackedStringArray()
	var in_region := false
	for line in src.split("\n"):
		if in_region:
			if line == SHARED_INCLUDE_END:
				out += _guard_shared_include("\n".join(region), macros)
				in_region = false
			else:
				region.append(line)
			continue
		if line == SHARED_INCLUDE_BEGIN:
			in_region = true
			region = PackedStringArray()
			continue
		out += line + "\n"
		if not injected and line.strip_edges().begins_with("#version"):
			out += inject
			injected = true
	return out

func _guard_shared_include(body: String, macros: Dictionary) -> String:
	var used := []
	for name in macros:
		var word := RegEx.new()
		if word.compile("\\b%s\\b" % str(name)) == OK and word.search(body) != null:
			used.append(name)
	var out := ""
	for name in used:
		out += "#undef %s\n" % str(name)
	out += body + "\n"
	for name in used:
		out += str(macros[name]) + "\n"
	return out

func _defines_key(defines: Dictionary) -> String:
	if defines.is_empty():
		return ""
	var keys := defines.keys()
	keys.sort()
	var s := ""
	for k in keys:
		s += "__%s_%s" % [k, str(defines[k])]
	return s

# Remove comments for boolean-context scanning only; assembled shader text is untouched.
# A state machine avoids false positives from `if (KEY)` examples in line/block comments.
func _strip_glsl_comments_for_scan(source: String) -> String:
	var out := ""
	var i := 0
	while i < source.length():
		if source[i] == "/" and i + 1 < source.length() and source[i + 1] == "/":
			i += 2
			while i < source.length() and source[i] != "\n":
				i += 1
			out += " "
		elif source[i] == "/" and i + 1 < source.length() and source[i + 1] == "*":
			i += 2
			while i + 1 < source.length() and not (source[i] == "*" and source[i + 1] == "/"):
				if source[i] == "\n":
					out += "\n"
				i += 1
			i = min(i + 2, source.length())
			out += " "
		else:
			out += source[i]
			i += 1
	return out

func _define_needs_bool(key: String, shader_source: String) -> bool:
	var scan := _strip_glsl_comments_for_scan(shader_source)
	var escaped := key  # Graph define keys are validated GLSL identifiers.
	var patterns := [
		"#define\\s+%s\\s+(?:true|false)\\b" % escaped,
		"\\bif\\s*\\(\\s*!?\\s*%s\\s*\\)" % escaped,
		"\\b!?\\s*%s\\s*\\?" % escaped,
		"\\b!?\\s*%s\\s*(?:&&|\\|\\|)" % escaped,
	]
	for pattern in patterns:
		var regex := RegEx.new()
		if regex.compile(pattern) == OK and regex.search(scan) != null:
			return true
	return false

# Graph JSON serializes compile-time booleans as numeric 0/1. GLSL 450 requires a
# real bool literal in a bare condition (`if (RIDGES)`, `if (INVERT)`), but some
# boolean metadata is consumed numerically (`if (RIDGES != 0)` in curl). Require
# both the declared boolean type and a comment-stripped boolean source context.
func _format_define_value(key: String, value, def: Dictionary, shader_source: String) -> String:
	for global_spec in def.get("globals", {}).values():
		if str(global_spec.get("define", "")) == key \
				and str(global_spec.get("type", "")) == "boolean" \
				and _define_needs_bool(key, shader_source):
			var truthy := bool(value) if typeof(value) == TYPE_BOOL else float(value) != 0.0
			return "true" if truthy else "false"
	return str(int(value))

func _load_fragment(ns: String, fn: String, prog: String) -> String:
	# Shaders live func-qualified at effects/<ns>/<func>/<prog>.glsl, mirroring the
	# reference <ns>/<func>/glsl/<prog> layout. This disambiguates funcs that share a
	# namespace + progName but have different shaders (pointsRender vs pointsBillboardRender:
	# both render/deposit, render/diffuse, render/blend — distinct programs).
	var path := _effective_shaders_dir().path_join("effects/%s/%s/%s.glsl" % [ns, fn, prog])
	var f := FileAccess.open(path, FileAccess.READ)
	if f == null:
		push_error("missing shader: " + path)
		last_shader_diagnostic = _shader_diag.make({
			"code": "ERR_SHADER_MISSING",
			"backend": "renderingdevice",
			"stage": "missing-source",
			"program": prog,
			"detail": "missing shader: " + path,
		})
		return ""
	var s := f.get_as_text()
	f.close()
	return _resolve_includes(s)

func _get_shader(cache_key: String, vert_src: String, frag_src: String) -> RID:
	var scoped_key := cache_key if _override_shaders_dir.is_empty() else (_override_shaders_dir + "|" + cache_key)
	if _shaders.has(scoped_key):
		return _shaders[scoped_key]
	var src := RDShaderSource.new()
	src.source_vertex = vert_src
	src.source_fragment = frag_src
	var spirv := rd.shader_compile_spirv_from_source(src)
	for stage in [RenderingDevice.SHADER_STAGE_VERTEX, RenderingDevice.SHADER_STAGE_FRAGMENT]:
		var e := spirv.get_stage_compile_error(stage)
		if e != "":
			push_error("[shader %s] %s" % [cache_key, e])
			last_shader_diagnostic = _shader_diag.make({
				"code": "ERR_SHADER_COMPILE",
				"backend": "renderingdevice",
				"stage": "compile",
				"program": cache_key,
				"detail": e,
				"messages": _shader_diag.parse_glsl_info_log(e),
				"source": vert_src if stage == RenderingDevice.SHADER_STAGE_VERTEX else frag_src,
			})
			return RID()
	var sh := rd.shader_create_from_spirv(spirv)
	if not sh.is_valid():
		# SPIR-V accepted the source but the driver-side link/linkage failed.
		var link_detail := "shader link failed: %s" % cache_key
		push_error("[shader %s] %s" % [cache_key, link_detail])
		last_shader_diagnostic = _shader_diag.make({
			"code": "ERR_SHADER_LINK",
			"backend": "renderingdevice",
			"stage": "link",
			"program": cache_key,
			"detail": link_detail,
		})
		return RID()
	_shaders[scoped_key] = sh
	return sh

# Reference blend-factor name -> Godot RenderingDevice.BLEND_FACTOR_*. The reference
# per-pass `blend: ['src','dst']` array (e.g. pointsBillboardRender's alpha deposit
# 'ONE'/'ONE_MINUS_SRC_ALPHA') names a WebGL blendFunc pair; map both color and alpha.
func _blend_factor(name: String) -> int:
	match name.to_upper().replace("-", "_"):
		"ONE":
			return RenderingDevice.BLEND_FACTOR_ONE
		"ZERO":
			return RenderingDevice.BLEND_FACTOR_ZERO
		"SRC_ALPHA":
			return RenderingDevice.BLEND_FACTOR_SRC_ALPHA
		"ONE_MINUS_SRC_ALPHA":
			return RenderingDevice.BLEND_FACTOR_ONE_MINUS_SRC_ALPHA
		"DST_ALPHA":
			return RenderingDevice.BLEND_FACTOR_DST_ALPHA
		"ONE_MINUS_DST_ALPHA":
			return RenderingDevice.BLEND_FACTOR_ONE_MINUS_DST_ALPHA
		"SRC_COLOR":
			return RenderingDevice.BLEND_FACTOR_SRC_COLOR
		"ONE_MINUS_SRC_COLOR":
			return RenderingDevice.BLEND_FACTOR_ONE_MINUS_SRC_COLOR
		"DST_COLOR":
			return RenderingDevice.BLEND_FACTOR_DST_COLOR
		"ONE_MINUS_DST_COLOR":
			return RenderingDevice.BLEND_FACTOR_ONE_MINUS_DST_COLOR
	push_error("unknown blend factor: " + name)
	return RenderingDevice.BLEND_FACTOR_ONE

# Resolve a pass's `blend` field to a blend descriptor + a stable pipeline-cache token.
#   blend: true            -> additive ONE/ONE on both color+alpha (agent deposit default)
#   blend: ['src','dst']   -> the named factor pair (premultiplied OVER etc.)
#   absent / false         -> no blend (replace)
func _resolve_blend(p: Dictionary) -> Dictionary:
	var b = p.get("blend", false)
	if typeof(b) == TYPE_ARRAY and b.size() == 2:
		var src := _blend_factor(str(b[0]))
		var dst := _blend_factor(str(b[1]))
		return {"enable": true, "src": src, "dst": dst, "key": "%d_%d" % [src, dst]}
	if typeof(b) == TYPE_BOOL and b:
		var one := RenderingDevice.BLEND_FACTOR_ONE
		return {"enable": true, "src": one, "dst": one, "key": "add"}
	return {"enable": false, "src": 0, "dst": 0, "key": "rep"}

func _get_pipeline(cache_key: String, shader: RID, fb_format: int, n_attach: int,
		primitive: int, blend_spec: Dictionary, vfmt: int, is_mesh: bool) -> RID:
	var scoped_key := cache_key if _override_shaders_dir.is_empty() else (_override_shaders_dir + "|" + cache_key)
	var key := "%s:%d:%d:%d:%s:%s" % [
		scoped_key, fb_format, n_attach, primitive, str(blend_spec.get("key", "rep")), str(is_mesh),
	]
	if _pipelines.has(key):
		return _pipelines[key]
	var blend := RDPipelineColorBlendState.new()
	for _i in n_attach:
		var a := RDPipelineColorBlendStateAttachment.new()
		if blend_spec.get("enable", false):
			# Named factors applied to both color and alpha. The default deposit case is
			# ONE/ONE (the reference notes Babylon's ALPHA_ADD (SRC_ALPHA,ONE) crushes
			# accumulation — additive must be straight ONE,ONE on both color and alpha).
			a.enable_blend = true
			a.src_color_blend_factor = blend_spec["src"]
			a.dst_color_blend_factor = blend_spec["dst"]
			a.color_blend_op = RenderingDevice.BLEND_OP_ADD
			a.src_alpha_blend_factor = blend_spec["src"]
			a.dst_alpha_blend_factor = blend_spec["dst"]
			a.alpha_blend_op = RenderingDevice.BLEND_OP_ADD
		blend.attachments.push_back(a)
	var raster := RDPipelineRasterizationState.new()
	var depth := RDPipelineDepthStencilState.new()
	if is_mesh:
		raster.cull_mode = RenderingDevice.POLYGON_CULL_BACK
		# Source mesh vertices are CCW in OpenGL's Y-up clip space. RenderingDevice's
		# Y-down viewport reverses their raster-space winding, so CLOCKWISE preserves
		# the reference's CCW-facing triangles and culls the same back faces.
		raster.front_face = RenderingDevice.POLYGON_FRONT_FACE_CLOCKWISE
		depth.enable_depth_test = true
		depth.enable_depth_write = true
		depth.depth_compare_operator = RenderingDevice.COMPARE_OP_LESS
	var p := rd.render_pipeline_create(shader, fb_format, vfmt, primitive, raster,
		RDPipelineMultisampleState.new(), depth, blend)
	if not p.is_valid():
		# execute_pass (the only caller) records the enriched
		# ERR_PIPELINE_CREATE diagnostic and bails before drawing; do not
		# cache the invalid RID either (caching it would make every retry
		# with the same key bind a dead pipeline).
		return p
	_pipelines[key] = p
	return p

# Vertex shader for a custom-draw program (agent deposit or mesh triangles):
# effects/<ns>/<func>/<prog>.vert.glsl.
func _load_vertex(ns: String, fn: String, prog: String) -> String:
	var path := _effective_shaders_dir().path_join("effects/%s/%s/%s.vert.glsl" % [ns, fn, prog])
	var f := FileAccess.open(path, FileAccess.READ)
	if f == null:
		push_error("missing vertex shader: " + path)
		last_shader_diagnostic = _shader_diag.make({
			"code": "ERR_SHADER_MISSING",
			"backend": "renderingdevice",
			"stage": "missing-source",
			"program": prog,
			"detail": "missing vertex shader: " + path,
		})
		return ""
	var s := f.get_as_text()
	f.close()
	return _resolve_includes(s)

# Draw-vertex count for a custom pass. count:number is literal; count:"input"/"auto"/"screen"
# derives the count from the mesh-position or agent-state input texture. Billboards expand ×6
# (two tris/quad) at the call site.
func _resolve_count(p: Dictionary) -> int:
	var c = p.get("count", 1)
	if typeof(c) == TYPE_STRING:
		var inputs: Dictionary = p.get("inputs", {})
		var src_id := str(inputs.get("meshPositions", inputs.get("xyzTex", "")))
		if src_id == "" or src_id == "none":
			for k in inputs:
				var t := str(inputs[k])
				if t != "none" and t != "":
					src_id = t
					break
		var d: Vector2i = _tex_dims.get(src_id, Vector2i(0, 0))
		if p.get("drawMode") == "triangles" and (d.x <= 0 or d.y <= 0):
			return 3
		return d.x * d.y
	return max(0, int(c))

# --- effect definitions + uniform packing ---------------------------------

func _load_effect_def(ns: String, fn: String) -> Dictionary:
	var key := ns + "/" + fn
	if _effect_defs.has(key):
		return _effect_defs[key]
	var path := _effective_effects_dir().path_join("%s/%s.json" % [ns, fn])
	var def := {}
	var f := FileAccess.open(path, FileAccess.READ)
	if f:
		var parsed = JSON.parse_string(f.get_as_text())
		f.close()
		if typeof(parsed) == TYPE_DICTIONARY:
			def = parsed
	_effect_defs[key] = def
	return def

func _type_width(t: String) -> int:
	match t:
		"vec2":
			return 2
		"vec3", "color":
			return 3
		"vec4":
			return 4
		_:
			return 1

# Synthesize a packed layout for a no-layout effect: fixed engine header (slots 0-2)
# then each `uniform` global from slot 3 in declaration order (multi-component values
# never straddle a vec4).
func _synth_layout(ns: String, fn: String, globals: Dictionary) -> Dictionary:
	var key := ns + "/" + fn
	if _synth_cache.has(key):
		return _synth_cache[key]
	var layout := {}
	for k in ENGINE_SYNTH:
		layout[k] = ENGINE_SYNTH[k]
	var letters := ["x", "y", "z", "w"]
	# Params start after the fixed engine header: slots 0-2 plus
	# invFullResolution's slot 3 (see ENGINE_SYNTH).
	var slot := 4
	var cursor := 0
	# colorModeUniform globals (surface maps like diffuseTex/heightTex) drive a
	# synthetic *_active float uniform that the shader reads but that has no
	# scalar global of its own. Pack them alongside the other synthesized
	# uniforms so the generated Params block exposes them.
	for gk in globals:
		var g = globals[gk]
		var cm := str(g.get("colorModeUniform", ""))
		if cm == "" or layout.has(cm):
			continue
		if cursor + 1 > 4:
			slot += 1
			cursor = 0
		layout[cm] = {"slot": slot, "components": letters[cursor]}
		cursor += 1
		if cursor >= 4:
			slot += 1
			cursor = 0
	for gk in globals:
		var g = globals[gk]
		if not g.has("uniform") or GLSL_KEYWORDS.has(str(g["uniform"])):
			continue
		if str(g.get("type", "")) == "mat3":
			if cursor > 0:
				slot += 1
				cursor = 0
			layout[str(g["uniform"])] = {"slot": slot, "components": "xyz", "columns": 3}
			slot += 3
			continue
		var w := _type_width(str(g.get("type", "float")))
		if cursor + w > 4:
			slot += 1
			cursor = 0
		var comps := ""
		for i in range(w):
			comps += letters[cursor + i]
		layout[str(g["uniform"])] = {"slot": slot, "components": comps}
		cursor += w
		if cursor >= 4:
			slot += 1
			cursor = 0
	# lensWarp's reference shader consumes the preceding pipeline's `speed` uniform,
	# even though its own definition does not redeclare it. Keep that inherited value
	# in the synthesized layout without introducing definition drift.
	if ns == "filter" and fn == "lensWarp":
		layout["speed"] = {"slot": slot, "components": letters[cursor]}
		cursor += 1
		if cursor >= 4:
			slot += 1
			cursor = 0
	# Pass-level uniforms that are no global's uniform (pointsEmit's layoutMode,
	# pointsBillboardRender's runLength): the expander resolves their values into
	# the pass's uniforms, so the layout only declares them. A pass uniform that
	# names a global takes that global's width; a literal is one float.
	var def := _load_effect_def(ns, fn)
	for pass_def in def.get("passes", []):
		var pass_uniforms = pass_def.get("uniforms") if pass_def is Dictionary else null
		if not (pass_uniforms is Dictionary):
			continue
		for u_name in pass_uniforms:
			if layout.has(str(u_name)) or ENGINE_GLOBALS.has(str(u_name)):
				continue
			var pw := 1
			var ref = pass_uniforms[u_name]
			if ref is String:
				for gk in globals:
					var g = globals[gk]
					if g is Dictionary and (str(gk) == ref or str(g.get("uniform", "")) == ref):
						pw = _type_width(str(g.get("type", "float")))
						break
			if cursor + pw > 4:
				slot += 1
				cursor = 0
			var pcomps := ""
			for i in range(pw):
				pcomps += letters[cursor + i]
			layout[str(u_name)] = {"slot": slot, "components": pcomps}
			cursor += pw
			if cursor >= 4:
				slot += 1
				cursor = 0
	# The view globals (view_context.gd) follow the params, so adding them
	# leaves every param's slot where it was.
	if cursor > 0:
		slot += 1
		cursor = 0
	for view_name in ["viewMatrix", "projectionMatrix", "inverseViewProjection"]:
		layout[view_name] = {"slot": slot, "components": "xyzw", "columns": 4}
		slot += 4
	layout["viewPosition"] = {"slot": slot, "components": "xyz"}
	slot += 1
	layout["viewNear"] = {"slot": slot, "components": "x"}
	layout["viewFar"] = {"slot": slot, "components": "y"}
	layout["viewTanHalfFov"] = {"slot": slot, "components": "z"}
	layout["viewOrthoHeight"] = {"slot": slot, "components": "w"}
	_synth_cache[key] = layout
	return layout

# UBO decl + #define block injected for synthesized (no-layout) effects.
func _synth_header(layout: Dictionary) -> String:
	var max_slot := 0
	for k in layout:
		max_slot = max(max_slot, int(layout[k]["slot"]) + int(layout[k].get("columns", 1)) - 1)
	var s := "layout(set=0,binding=0,std140) uniform Params { vec4 data[%d]; };\n" % (max_slot + 1)
	for k in layout:
		if int(layout[k].get("columns", 1)) == 3:
			var slot := int(layout[k]["slot"])
			s += "#define %s mat3(data[%d].xyz, data[%d].xyz, data[%d].xyz)\n" % [k, slot, slot + 1, slot + 2]
		elif int(layout[k].get("columns", 1)) == 4:
			var slot4 := int(layout[k]["slot"])
			s += "#define %s mat4(data[%d], data[%d], data[%d], data[%d])\n" % [k, slot4, slot4 + 1, slot4 + 2, slot4 + 3]
		else:
			s += "#define %s data[%d].%s\n" % [k, int(layout[k]["slot"]), str(layout[k]["components"])]
	return s

func _engine_value(name: String) -> Array:
	# Under tiling these globals describe the full image, not the tile canvas
	# (reference pipeline.js getUniforms): fullResolution, invFullResolution
	# and the aspect ratio all follow _tile_full_resolution.
	var full := _tile_full_resolution if _tile_full_resolution != Vector2i.ZERO else screen
	match name:
		"resolution":
			return [float(screen.x), float(screen.y)]
		"fullResolution":
			return [float(full.x), float(full.y)]
		"tileOffset":
			return [_tile_offset.x, _tile_offset.y]
		"time":
			return [_time]
		"aspectRatio":
			return [float(full.x) / float(full.y) if full.y != 0 else 1.0]
		"aspectInv":
			var aspect := float(full.x) / float(full.y) if full.y != 0 else 1.0
			return [1.0 / aspect if aspect != 0.0 else 1.0]
		"invFullResolution":
			# The CPU reciprocal of fullResolution (reference pipeline.js
			# getUniforms): under tiling fullResolution is the full render
			# size, not the canvas size.
			var inv_w := 1.0
			var inv_h := 1.0
			if full.x != 0:
				inv_w = 1.0 / float(full.x)
			if full.y != 0:
				inv_h = 1.0 / float(full.y)
			return [inv_w, inv_h]
		"renderScale":
			return [_render_scale]
		"deltaTime":
			return [_delta_time]
		"frame":
			return [float(_frame_index)]
	if ViewContext.NAMES.has(name):
		var camera := _current_camera()
		var view_key := [screen, _tile_offset, _tile_full_resolution, camera]
		if _view_globals_key != view_key:
			_view_globals = ViewContext.view_globals(screen.x, screen.y, _tile_offset, _tile_full_resolution, camera)
			_view_globals_key = view_key
		return _view_globals[name]
	return [0.0]

func _comp_offsets(components: String) -> Array:
	var m := {"x": 0, "y": 1, "z": 2, "w": 3}
	var out := []
	for c in components:
		out.append(m[c])
	return out

func _finite_number(value) -> bool:
	return (value is float or value is int) and is_finite(float(value))

func _automation_type(value) -> String:
	if not (value is Dictionary):
		return ""
	var kind := str(value.get("type", ""))
	if kind in ["Oscillator", "Midi", "Audio"]:
		return kind
	var ast = value.get("_ast")
	if ast is Dictionary:
		kind = str(ast.get("type", ""))
		if kind in ["Oscillator", "Midi", "Audio"]:
			return kind
	return ""

func _is_automation_value(value) -> bool:
	return _automation_type(value) != ""

func _scale_automation_value(value: float, value_range) -> float:
	if not (value_range is Dictionary) or not _finite_number(value_range.get("min")) \
			or not _finite_number(value_range.get("max")):
		return value
	return float(value_range["min"]) + value * (float(value_range["max"]) - float(value_range["min"]))

func _resolve_automation_field(value, normalized_time: float, value_range: Dictionary,
		depth: int, fallback: float, wall_time: float, stack: Array) -> float:
	if _is_automation_value(value):
		return _evaluate_automation(value, normalized_time, value_range, depth + 1, wall_time, stack)
	return float(value) if _finite_number(value) else fallback

func _has_dynamic_automation_fields(config: Dictionary) -> bool:
	var fields := ["min", "max", "sensitivity"] if _automation_type(config) == "Midi" else ["min", "max"]
	for field in fields:
		if _is_automation_value(config.get(field)):
			return true
	return false

func _osc_sine(t: float) -> float:
	return (1.0 - cos(t * TAU)) * 0.5

func _osc_tri(t: float) -> float:
	var fraction: float = t - floor(t)
	return 1.0 - abs(fraction * 2.0 - 1.0)

func _osc_saw(t: float) -> float:
	return t - floor(t)

func _osc_saw_inverse(t: float) -> float:
	return 1.0 - (t - floor(t))

func _osc_square(t: float) -> float:
	return 1.0 if t - floor(t) >= 0.5 else 0.0

func _automation_hash21(px: float, py: float, seed: float) -> float:
	var x := fmod(px * 234.34 + seed, 1.0)
	var y := fmod(py * 435.345 + seed, 1.0)
	if x < 0.0:
		x += 1.0
	if y < 0.0:
		y += 1.0
	var p := x + y + (x + y) * 34.23
	return fmod(x * y * p, 1.0)

func _automation_noise2d(px: float, py: float, seed: float) -> float:
	var ix := floor(px)
	var iy := floor(py)
	var fx: float = px - ix
	var fy: float = py - iy
	fx = fx * fx * (3.0 - 2.0 * fx)
	fy = fy * fy * (3.0 - 2.0 * fy)
	var a := _automation_hash21(ix, iy, seed)
	var b := _automation_hash21(ix + 1.0, iy, seed)
	var c := _automation_hash21(ix, iy + 1.0, seed)
	var d := _automation_hash21(ix + 1.0, iy + 1.0, seed)
	return a * (1.0 - fx) * (1.0 - fy) + b * fx * (1.0 - fy) \
		+ c * (1.0 - fx) * fy + d * fx * fy

func _osc_noise(t: float, seed: float) -> float:
	var angle := fmod(t, 1.0) * TAU
	var loop_x := cos(angle) * 2.0
	var loop_y := sin(angle) * 2.0
	var first := _automation_noise2d(loop_x + seed, loop_y + seed, seed)
	var second := _automation_noise2d(loop_x + seed * 2.0, loop_y + seed * 2.0, seed)
	return (first + second) * 0.5

# Two-stage periodic noise (oscKind.noise2d, kind 6), mirroring the osc2d effect:
# speed is applied once, after the first periodic wrap. osc() has no spatial
# position, so both stages sample a fixed seed-derived position.
func _osc_noise2d(time: float, speed: float, seed: float) -> float:
	var px := (absf(fmod(seed, 16.0)) + 0.5) / 16.0
	var py := (absf(fmod(floor(seed / 16.0), 16.0)) + 0.5) / 16.0
	var time_noise := _automation_noise2d(px, py, seed + 12345.0)
	var value_noise := _automation_noise2d(px, py, seed)
	var scaled_time := (sin((time - time_noise) * TAU) + 1.0) * 0.5 * speed
	return (sin((scaled_time - value_noise) * TAU) + 1.0) * 0.5

func _osc_primitive(kind: int, x: float):
	var whole := floor(x)
	var fraction: float = x - whole
	match kind:
		0:
			return x * 0.5 - sin(x * TAU) / (2.0 * TAU)
		1:
			var partial: float = fraction * fraction if fraction < 0.5 \
				else 2.0 * fraction - fraction * fraction - 0.5
			return whole * 0.5 + partial
		2:
			return whole * 0.5 + fraction * fraction * 0.5
		3:
			return x - (whole * 0.5 + fraction * fraction * 0.5)
		4:
			return whole * 0.5 + max(0.0, fraction - 0.5)
	return null

func _can_integrate_oscillator_exactly(config: Dictionary) -> bool:
	var kind = config.get("oscType")
	if not _finite_number(kind) or kind < 0 or kind > 4:
		return false
	for field in ["min", "max", "speed", "offset", "seed"]:
		if not _finite_number(config.get(field)):
			return false
	return true

func _integrate_simple_oscillator(config: Dictionary, normalized_time: float, wall_time: float) -> float:
	var speed := float(config.get("speed"))
	if speed == 0.0:
		return _evaluate_oscillator(config, 0.0, 0, wall_time, []) * normalized_time
	var start = _osc_primitive(int(config.get("oscType")), float(config.get("offset")))
	var finish = _osc_primitive(int(config.get("oscType")),
		float(config.get("offset")) + speed * normalized_time)
	var raw_integral: float = (finish - start) / speed
	return float(config.get("min")) * normalized_time \
		+ (float(config.get("max")) - float(config.get("min"))) * raw_integral

func _integrate_automation(config: Dictionary, normalized_time: float, value_range: Dictionary,
		depth: int, wall_time: float, stack: Array) -> float:
	var integral: float
	var kind := _automation_type(config)
	if kind == "Oscillator" and _can_integrate_oscillator_exactly(config):
		integral = _integrate_simple_oscillator(config, normalized_time, wall_time)
	elif (kind == "Midi" or kind == "Audio") and not _has_dynamic_automation_fields(config):
		integral = _evaluate_automation(config, normalized_time, null, depth + 1, wall_time, stack) * normalized_time
	else:
		var rule: Dictionary = INTEGRATION_RULES[min(depth, INTEGRATION_RULES.size() - 1)]
		var midpoint := normalized_time * 0.5
		var half_width := normalized_time * 0.5
		var total := 0.0
		for i in range(rule["nodes"].size()):
			var sample_time: float = midpoint + half_width * float(rule["nodes"][i])
			total += float(rule["weights"][i]) * _evaluate_automation(
				config, sample_time, null, depth + 1, wall_time, stack)
		integral = half_width * total
	if value_range is Dictionary and _finite_number(value_range.get("min")) \
			and _finite_number(value_range.get("max")):
		return float(value_range["min"]) * normalized_time \
			+ integral * (float(value_range["max"]) - float(value_range["min"]))
	return integral

func _state_field(state, field: String, fallback = 0.0):
	if state is Dictionary:
		return state.get(field, fallback)
	if state is Object:
		var value = state.get(field)
		return fallback if value == null else value
	return fallback

func _selected_midi_state(config: Dictionary):
	if _midi_state == null:
		return null
	var has_selector := config.has("name") or config.has("id")
	if not has_selector:
		return _midi_state
	if _midi_state is Object:
		for method in ["get_port_state", "getPortState"]:
			if _midi_state.has_method(method):
				return _midi_state.call(method, config)
	if not (_midi_state is Dictionary) or not (_midi_state.get("ports") is Dictionary):
		return null
	var ports: Dictionary = _midi_state["ports"]
	if config.has("id"):
		var entry = ports.get(config["id"])
		return entry.get("state") if entry is Dictionary and entry.get("connected", true) else null
	var matched_state = null
	for entry in ports.values():
		if entry is Dictionary and entry.get("connected", true) and entry.get("name") == config.get("name"):
			if matched_state != null:
				return null
			matched_state = entry.get("state")
	return matched_state

func _midi_channel(state, channel_number: int):
	if state is Object:
		for method in ["get_channel", "getChannel"]:
			if state.has_method(method):
				return state.call(method, channel_number)
	if state is Dictionary and state.get("channels") is Dictionary:
		var channels: Dictionary = state["channels"]
		return channels.get(channel_number, channels.get(str(channel_number),
			channels.get(1, channels.get("1", {}))))
	return null

func _evaluate_midi(config: Dictionary, midi_state, wall_time: float,
		minimum: float, maximum: float, sensitivity: float) -> float:
	if config.get("_invalid", false) or midi_state == null:
		return minimum
	var mode: int = int(config.get("mode", 4))
	var has_zone := config.has("zone")
	if has_zone and (config.has("channel") or not _integer_in(config.get("zone"), 0, 1)):
		return minimum
	if config.has("members") and (not has_zone or not _integer_in(config["members"], 1, 15)):
		return minimum
	if not has_zone and mode >= 5 and not _integer_in(config.get("channel"), 1, 16):
		return minimum
	var voice = null
	if has_zone:
		if midi_state is Object:
			for method in ["get_zone_voice", "getZoneVoice"]:
				if midi_state.has_method(method):
					voice = midi_state.call(method, config)
					break
		if voice == null:
			return minimum
	var channel = _state_field(voice, "channel", null) if has_zone \
		else _midi_channel(midi_state, int(config.get("channel", 1)))
	if channel == null:
		return minimum
	var note = voice if voice != null else channel
	var note_key = _state_field(note, "key", 0)
	if mode == 5 or mode == 6:
		var cc = config.get("cc", 1)
		if not _integer_in(cc, 0, 31 if mode == 6 else 127):
			return minimum
		var raw := _midi_index(_state_field(channel, "cc14" if mode == 6 else "cc", null), int(cc))
		return minimum + raw / (16383.0 if mode == 6 else 127.0) * (maximum - minimum)
	if mode == 7:
		if not _integer_in(config.get("nrpn"), 0, 16382):
			return minimum
		return minimum + _midi_index(_state_field(channel, "nrpn", null), int(config["nrpn"])) \
			/ 16383.0 * (maximum - minimum)
	if mode == 8:
		return minimum + float(_state_field(channel, "pitchBend", 8192)) / 16383.0 * (maximum - minimum)
	if mode == 9:
		return minimum + float(_state_field(channel, "pressure", 0)) / 127.0 * (maximum - minimum)
	if mode == 10:
		return minimum + _midi_index(_state_field(channel, "polyPressure", null), int(note_key)) \
			/ 127.0 * (maximum - minimum)
	var raw_value := 0.0
	var gate := 1.0 if voice != null else float(_state_field(note, "gate", 0.0))
	match mode:
		0:
			raw_value = float(note_key)
		1:
			if gate == 1.0:
				raw_value = float(note_key)
		2:
			if gate == 1.0:
				raw_value = float(_state_field(note, "velocity", 0.0))
		3:
			if gate == 1.0:
				raw_value = float(note_key)
				var decay := min(1.0, (wall_time - float(_state_field(note, "time", 0.0))) \
					* sensitivity * 0.001)
				raw_value *= 1.0 - decay
		_:
			if gate == 1.0:
				raw_value = float(_state_field(note, "velocity", 0.0))
				var decay := min(1.0, (wall_time - float(_state_field(note, "time", 0.0))) \
					* sensitivity * 0.001)
				raw_value *= 1.0 - decay
	return minimum + raw_value / 127.0 * (maximum - minimum)

func _integer_in(value, minimum: int, maximum: int) -> bool:
	return _finite_number(value) and floorf(float(value)) == float(value) \
		and value >= minimum and value <= maximum

func _midi_index(values, key: int) -> float:
	if values is Dictionary:
		return float(values.get(key, values.get(str(key), 0)))
	if values is Array or values is PackedByteArray or values is PackedInt32Array \
			or values is PackedFloat32Array or values is PackedFloat64Array:
		return float(values[key]) if key >= 0 and key < values.size() else 0.0
	return 0.0

func _has_audio_selector(config: Dictionary) -> bool:
	var source = config.get("_ast")
	if not (source is Dictionary) or source.get("type") != "Audio":
		source = config
	for field in ["name", "id", "channel"]:
		if config.has(field) or source.has(field):
			return true
	return false

func _valid_audio_selector(config: Dictionary) -> bool:
	var source = config.get("_ast")
	if not (source is Dictionary) or source.get("type") != "Audio":
		source = config
	for field in ["name", "id", "channel"]:
		if source.has(field) and not config.has(field):
			return false
	if config.has("name") and (not (config["name"] is String) or config["name"].is_empty()):
		return false
	if config.has("id") and (not (config["id"] is String) or config["id"].is_empty() or not config.has("name")):
		return false
	return _integer_in(config.get("channel"), 1, 32)

func _selected_audio_state(config: Dictionary):
	if _audio_state == null:
		return null
	var has_selector := _has_audio_selector(config)
	if not has_selector:
		return _audio_state
	if not _valid_audio_selector(config):
		return null
	if _audio_state is Object:
		for method in ["get_device_channel_state", "getDeviceChannelState"]:
			if _audio_state.has_method(method):
				return _audio_state.call(method, config)
	if not (_audio_state is Dictionary) or not (_audio_state.get("devices") is Dictionary):
		return null
	var devices: Dictionary = _audio_state["devices"]
	var entry = devices.get(config.get("id")) if config.has("id") else null
	if not config.has("id") and config.has("name"):
		for candidate in devices.values():
			if candidate is Dictionary and candidate.get("connected", true) \
					and candidate.get("name") == config.get("name"):
				if entry != null:
					return null
				entry = candidate
	if not (entry is Dictionary) or not entry.get("connected", true):
		return null
	var channels = entry.get("channels")
	if channels is Dictionary:
		return channels.get(config.get("channel"), channels.get(str(config.get("channel"))))
	return null

func _evaluate_audio(config: Dictionary, audio_state, minimum: float, maximum: float) -> float:
	if config.get("_invalid", false) or audio_state == null:
		return minimum
	var raw_value := 0.0
	match int(config.get("band", -1)):
		0:
			raw_value = float(_state_field(audio_state, "low", 0.0))
		1:
			raw_value = float(_state_field(audio_state, "mid", 0.0))
		2:
			raw_value = float(_state_field(audio_state, "high", 0.0))
		3:
			raw_value = float(_state_field(audio_state, "vol", 0.0))
		4:
			if _state_field(audio_state, "rawReady", false) != true \
					and _state_field(audio_state, "raw_ready", false) != true:
				return minimum
			raw_value = (clampf(float(_state_field(audio_state, "raw", 0.0)), -1.0, 1.0) + 1.0) * 0.5
	return minimum + clampf(raw_value, 0.0, 1.0) * (maximum - minimum)

func _evaluate_oscillator(config: Dictionary, normalized_time: float, depth: int,
		wall_time: float, stack: Array) -> float:
	var minimum := _resolve_automation_field(config.get("min"), normalized_time,
		AUTOMATION_FIELD_RANGES["unit"], depth, 0.0, wall_time, stack)
	var maximum := _resolve_automation_field(config.get("max"), normalized_time,
		AUTOMATION_FIELD_RANGES["unit"], depth, 1.0, wall_time, stack)
	var offset := _resolve_automation_field(config.get("offset"), normalized_time,
		AUTOMATION_FIELD_RANGES["oscillatorOffset"], depth, 0.0, wall_time, stack)
	var seed := _resolve_automation_field(config.get("seed"), normalized_time,
		AUTOMATION_FIELD_RANGES["oscillatorSeed"], depth, 1.0, wall_time, stack)
	var speed = config.get("speed")
	var phase := _integrate_automation(speed, normalized_time,
		AUTOMATION_FIELD_RANGES["oscillatorSpeed"], depth, wall_time, stack) \
		if speed is Dictionary and _is_automation_value(speed) \
		else normalized_time * (float(speed) if _finite_number(speed) else 1.0)
	var t := phase + offset
	var raw_value := 0.0
	match int(config.get("oscType", -1)):
		0:
			raw_value = _osc_sine(t)
		1:
			raw_value = _osc_tri(t)
		2:
			raw_value = _osc_saw(t)
		3:
			raw_value = _osc_saw_inverse(t)
		4:
			raw_value = _osc_square(t)
		5:
			raw_value = _osc_noise(t, seed)
		6:
			var rate := _resolve_automation_field(speed, normalized_time,
				AUTOMATION_FIELD_RANGES["oscillatorSpeed"], depth, 1.0, wall_time, stack)
			raw_value = _osc_noise2d(normalized_time + offset, rate if is_finite(rate) else 1.0, seed)
	return minimum + raw_value * (maximum - minimum)

func _automation_stack_has(stack: Array, config: Dictionary) -> bool:
	for active in stack:
		if is_same(active, config):
			return true
	return false

func _evaluate_automation(config: Dictionary, normalized_time: float, value_range = null,
		depth: int = 0, wall_time: float = -1.0, stack: Array = []) -> float:
	if not _is_automation_value(config) or depth > MAX_AUTOMATION_DEPTH \
			or _automation_stack_has(stack, config):
		return _scale_automation_value(0.0, value_range)
	if wall_time < 0.0:
		wall_time = float(Time.get_ticks_msec())
	stack.push_back(config)
	var value := 0.0
	match _automation_type(config):
		"Oscillator":
			value = _evaluate_oscillator(config, normalized_time, depth, wall_time, stack)
		"Midi":
			var minimum := _resolve_automation_field(config.get("min"), normalized_time,
				AUTOMATION_FIELD_RANGES["unit"], depth, 0.0, wall_time, stack)
			var maximum := _resolve_automation_field(config.get("max"), normalized_time,
				AUTOMATION_FIELD_RANGES["unit"], depth, 1.0, wall_time, stack)
			var sensitivity := _resolve_automation_field(config.get("sensitivity"), normalized_time,
				AUTOMATION_FIELD_RANGES["midiSensitivity"], depth, 1.0, wall_time, stack)
			value = _evaluate_midi(config, _selected_midi_state(config), wall_time,
				minimum, maximum, sensitivity)
		"Audio":
			if config.get("_invalid", false):
				value = float(config.get("min")) if _finite_number(config.get("min")) else 0.0
			else:
				var minimum := _resolve_automation_field(config.get("min"), normalized_time,
					AUTOMATION_FIELD_RANGES["unit"], depth, 0.0, wall_time, stack)
				var maximum := _resolve_automation_field(config.get("max"), normalized_time,
					AUTOMATION_FIELD_RANGES["unit"], depth, 1.0, wall_time, stack)
				value = _evaluate_audio(config, _selected_audio_state(config), minimum, maximum)
	stack.pop_back()
	return _scale_automation_value(value, value_range)

func resolve_uniform_value(value, normalized_time: float, param_spec = null,
		resolve_frame_function: bool = true):
	last_resolve_error = ""
	if value is Array:
		var has_bound := false
		for item in value:
			if _is_automation_value(item):
				has_bound = true
				break
		if has_bound:
			var out := []
			for i in value.size():
				var item = value[i]
				if _is_automation_value(item):
					var comp_range = null
					if param_spec is Dictionary:
						var mn = param_spec.get("min")
						var mx = param_spec.get("max")
						var cmin = mn[i] if (mn is Array and i < mn.size()) else mn
						var cmax = mx[i] if (mx is Array and i < mx.size()) else mx
						if _finite_number(cmin) or _finite_number(cmax):
							comp_range = {"min": cmin, "max": cmax}
					out.append(_evaluate_automation(item, normalized_time, comp_range))
				else:
					out.append(item)
			return out
	var is_frame_func := resolve_frame_function and is_runtime_integer_function(value, param_spec)
	if not is_frame_func and not _is_automation_value(value):
		return value
	var resolved
	if is_frame_func:
		var eval_res := _evaluate_frame_function(value)
		if not eval_res["ok"]:
			last_resolve_error = "Runtime integer function failed: %s" % str(eval_res["error"])
			push_error(last_resolve_error)
			return NAN
		resolved = eval_res["value"]
	else:
		resolved = _evaluate_automation(value, normalized_time, param_spec)
	if param_spec is Dictionary and str(param_spec.get("type", "")) == "int":
		if _is_legacy_1x_active():
			if bool(param_spec.get("legacyRound", false)) and _finite_number(resolved):
				return DiscreteInt.round_discrete_canonical(float(resolved))
			return resolved
		var coerced := DiscreteInt.coerce_discrete_int(
			resolved, param_spec.get("min"), param_spec.get("max"), is_frame_func)
		if not coerced["ok"]:
			last_resolve_error = "Automation value for integer parameter must be finite and within |round(value)| < 2^24 (got %s)" % str(resolved)
			push_error(last_resolve_error)
			return NAN
		return coerced["value"]
	return resolved

func _visit_audio_requirements(value, result: Dictionary, selected_keys: Dictionary,
		depth: int = 0) -> void:
	if depth > 64:
		return
	if value is Dictionary and _automation_type(value) == "Audio":
		var source = value.get("_ast")
		if not (source is Dictionary) or source.get("type") != "Audio":
			source = value
		var has_selector_intent: bool = value.has("name") or value.has("id") or value.has("channel") \
			or source.has("name") or source.has("id") or source.has("channel")
		var band = value.get("band")
		var has_valid_band: bool = not value.get("_invalid", false) and _finite_number(band) \
			and floorf(float(band)) == float(band) and band >= 0 and band <= 4
		if not has_valid_band:
			return
		_visit_audio_requirements(value.get("min"), result, selected_keys, depth + 1)
		_visit_audio_requirements(value.get("max"), result, selected_keys, depth + 1)
		if has_selector_intent and _valid_audio_selector(value):
			var requirement := {
				"id": value.get("id") if value.get("id") is String and not str(value.get("id")).is_empty() else null,
				"name": value.get("name"),
				"channel": value.get("channel"),
				"needsRaw": int(band) == 4,
			}
			var key := JSON.stringify([requirement["id"], requirement["name"], requirement["channel"]])
			if selected_keys.has(key):
				var index: int = selected_keys[key]
				if requirement["needsRaw"]:
					result["selected"][index]["needsRaw"] = true
			else:
				selected_keys[key] = result["selected"].size()
				result["selected"].append(requirement)
		elif not has_selector_intent:
			result["needsLegacy"] = true
			if int(band) == 4:
				result["needsLegacyRaw"] = true
		return
	if value is Array:
		for item in value:
			_visit_audio_requirements(item, result, selected_keys, depth + 1)
	elif value is Dictionary:
		for key in value:
			if key != "_ast":
				_visit_audio_requirements(value[key], result, selected_keys, depth + 1)

func get_audio_input_requirements(graph: Dictionary) -> Dictionary:
	var result := {"needsLegacy": false, "needsLegacyRaw": false, "selected": []}
	var selected_keys := {}
	for pass_data in graph.get("passes", []):
		if pass_data is Dictionary:
			var effect_def := _load_effect_def(str(pass_data.get("namespace", "")),
				str(pass_data.get("func", "")))
			if effect_def.get("tags") is Array and effect_def["tags"].has("audio"):
				result["needsLegacy"] = true
			_visit_audio_requirements(pass_data.get("uniforms", {}), result, selected_keys)
	return result

func _value_floats(v) -> Array:
	if typeof(v) == TYPE_BOOL:
		return [1.0 if v else 0.0]
	if typeof(v) == TYPE_ARRAY:
		var out := []
		for x in v:
			out.append(float(x))
		return out
	if typeof(v) == TYPE_INT or typeof(v) == TYPE_FLOAT:
		return [float(v)]
	return []

func _spec_for_uniform(globals: Dictionary, uniform_name: String):
	if globals.has(uniform_name) and globals[uniform_name] is Dictionary:
		return globals[uniform_name]
	for global_spec in globals.values():
		if global_spec is Dictionary and str(global_spec.get("uniform", "")) == uniform_name:
			return global_spec
	return null

func _default_for_uniform(globals: Dictionary, uniform_name: String):
	var spec = _spec_for_uniform(globals, uniform_name)
	if spec is Dictionary and spec.has("default"):
		return spec["default"]
	return null

func _audio_values(name: String) -> Array:
	_ensure_audio_storage()
	var source := _audio_waveform if name.begins_with("audioWaveform_") else _audio_spectrum
	var group := int(name.get_slice("_", 1))
	var start := group * 4
	return [source[start], source[start + 1], source[start + 2], source[start + 3]]

func _audio_layout(fn: String) -> Dictionary:
	if _audio_layouts.has(fn):
		return _audio_layouts[fn]
	var prefix := "audioWaveform" if fn == "scope" else "audioSpectrum"
	var layout := {
		"resolution": {"slot": 0, "components": "xy"},
		"time": {"slot": 0, "components": "z"},
		"tileOffset": {"slot": 1, "components": "xy"},
		"fullResolution": {"slot": 1, "components": "zw"},
		"lineColor": {"slot": 2, "components": "xyz"},
		"lineThickness": {"slot": 2, "components": "w"},
		"gain": {"slot": 3, "components": "x"},
	}
	for group in 32:
		layout["%s_%d" % [prefix, group]] = {"slot": 4 + group, "components": "xyzw"}
	_audio_layouts[fn] = layout
	return layout

var last_pack_error: String = ""

# The program-camera renderers whose rotation parameter is in degrees and whose
# shaders read radians (reference pipeline.js RADIAN_ROTATION_RENDERERS and
# _withRotationRadians). A legacy 1.x edition keeps degrees.
const RADIAN_ROTATION_RENDERERS := {"renderLandscape3d": true, "pointsRender": true, "pointsBillboardRender": true}

func _rotation_in_radians(p: Dictionary) -> bool:
	return _override_shaders_dir.is_empty() and str(p.get("namespace", "")) == "render" \
		and RADIAN_ROTATION_RENDERERS.has(str(p.get("func", "")))

func pack_with_layout(layout: Dictionary, globals: Dictionary, p: Dictionary) -> PackedByteArray:
	last_pack_error = ""
	var max_slot := 0
	for name in layout:
		max_slot = max(max_slot, int(layout[name]["slot"]) + int(layout[name].get("columns", 1)) - 1)
	var data := PackedFloat32Array()
	data.resize((max_slot + 1) * 4)
	var pass_u: Dictionary = p.get("uniforms", {})
	var uniform_specs: Dictionary = p.get("uniformSpecs", {})
	for name in layout:
		var slot := int(layout[name]["slot"])
		var offs := _comp_offsets(str(layout[name]["components"]))
		var vals: Array
		var spec = _spec_for_uniform(globals, str(name))
		if str(name).begins_with("audioWaveform_") or str(name).begins_with("audioSpectrum_"):
			vals = _audio_values(str(name))
		elif ENGINE_GLOBALS.has(name):
			vals = _engine_value(name)
		elif pass_u.has(name):
			var u_spec = uniform_specs.get(name)
			var effective_spec = u_spec if u_spec is Dictionary else spec
			var sizes_texture := _sizes_texture(p, str(name))
			var resolved_val = resolve_uniform_value(pass_u[name], _time, effective_spec, not sizes_texture)
			if not last_resolve_error.is_empty():
				last_pack_error = last_resolve_error
				return PackedByteArray()
			vals = _value_floats(resolved_val)
		else:
			var default_value = _default_for_uniform(globals, str(name))
			vals = _value_floats(default_value) if default_value != null else [0.0]
		if str(name) == "rotation" and _rotation_in_radians(p):
			var radians := []
			for degrees in vals:
				radians.append(float(degrees) * PI / 180.0)
			vals = radians
		if spec is Dictionary and str(spec.get("type", "")) == "int" and vals.size() > 0:
			var coerced := DiscreteInt.coerce_discrete_int(vals[0], spec.get("min"), spec.get("max"))
			if not coerced["ok"]:
				last_pack_error = "Discrete int uniform '%s' out of exact f32 range (got %s)" % [str(name), str(vals[0])]
				push_error(last_pack_error)
				return PackedByteArray()
			vals = [float(coerced["value"])]
		var columns := int(layout[name].get("columns", 1))
		if columns == 3:
			for column in 3:
				for row in 3:
					var source_index := column * 3 + row
					if source_index < vals.size():
						data[(slot + column) * 4 + row] = vals[source_index]
		elif columns == 4:
			for i in range(min(16, vals.size())):
				data[slot * 4 + i] = vals[i]
		else:
			for i in range(min(offs.size(), vals.size())):
				data[slot * 4 + offs[i]] = vals[i]
	return data.to_byte_array()

func _pack_pass(p: Dictionary) -> PackedByteArray:
	var ns := str(p.get("namespace"))
	var fn := str(p.get("func"))
	var def := _load_effect_def(ns, fn)
	var globals: Dictionary = def.get("globals", {})
	# A DECLARED layout (uniformLayout, or uniformLayouts[prog]) is used verbatim even when
	# it is empty {} — that means "the .glsl declares its own UBO with no mapped params"
	# (e.g. filter/invert). Only effects with NO layout declaration get a synthesized one.
	if _has_layout(def, p):
		return pack_with_layout(_layout_for(def, p), globals, p)
	return pack_with_layout(_synth_layout(ns, fn, globals), globals, p)

# Whether the effect DECLARES a uniform layout for this pass: a single `uniformLayout`
# (any value, including empty {}), or a per-program `uniformLayouts[progName]` (multi-
# program effects like cellularAutomata's ca/caFb). Drives both the synth-header decision
# and packing. An empty {} still counts as declared — do NOT confuse "empty" with "absent".
func _has_layout(def: Dictionary, p: Dictionary) -> bool:
	if str(def.get("namespace", "")) == "synth" and str(def.get("func", "")) in ["scope", "spectrum"]:
		return true
	if def.has("uniformLayout"):
		return true
	if def.has("uniformLayouts"):
		return def["uniformLayouts"].has(str(p.get("progName", p.get("func"))))
	return false

# The declared layout dict for a pass (only meaningful when _has_layout is true).
func _layout_for(def: Dictionary, p: Dictionary) -> Dictionary:
	if str(def.get("namespace", "")) == "synth" and str(def.get("func", "")) in ["scope", "spectrum"]:
		return _audio_layout(str(def["func"]))
	if def.has("uniformLayouts"):
		return def["uniformLayouts"].get(str(p.get("progName", p.get("func"))), {})
	return def.get("uniformLayout", {})

# --- execution ------------------------------------------------------------

# A pass is one of five draws, dispatched on outputs + drawMode:
#   fullscreen  — 1 output, fullscreen triangle (the 93 isolation effects + blit)
#   MRT         — N outputs (drawBuffers>1), fullscreen triangle into N attachments
#                 (agent state updates: pointsEmit/init, flow/agent write xyz+vel+rgba)
#   points      — drawMode "points": N procedural point primitives, one per agent, custom
#                 vertex shader fetching agent position from the state textures (deposit)
#   billboards  — drawMode "billboards": N×6 procedural triangles (agent quads)
#   triangles   — drawMode "triangles": N procedural mesh vertices from texture inputs
# Custom draws do not clear. Point/billboard passes accumulate onto the trail the copy
# pass just produced; triangle passes preserve the preceding background clear pass.
func execute_pass(p: Dictionary) -> bool:
	var ptype := str(p.get("passType", "effect"))
	var draw_mode := str(p.get("drawMode", ""))
	var is_custom_draw := draw_mode == "points" or draw_mode == "billboards" or draw_mode == "triangles"
	var cache_key := _pass_cache_key(p)
	var frag_src := ""
	var vert_src := FULLSCREEN_VS
	if ptype == "blit":
		frag_src = BLIT_FS
	else:
		var ns := str(p.get("namespace"))
		var fn := str(p.get("func"))
		# Shaders are keyed by progName (an effect may have several programs, e.g.
		# blur -> blurH/blurV); the effect DEFINITION (globals/layout) is keyed by func.
		var prog := str(p.get("progName", fn))
		var defs: Dictionary = p.get("defines", {})
		var def := _load_effect_def(ns, fn)
		var raw_frag := _load_fragment(ns, fn, prog)
		var inject := ""
		for k in defs:
			inject += "#define %s %s\n" % [k, _format_define_value(str(k), defs[k], def, raw_frag)]
		# Synthesize + inject the UBO only for true no-layout effects. Effects that DECLARE
		# a layout (uniformLayout — even empty {} — or uniformLayouts[prog]) declare their
		# own Params block in the .glsl; injecting one too would duplicate it.
		if not _has_layout(def, p):
			inject += _synth_header(_synth_layout(ns, fn, def.get("globals", {})))
		frag_src = _inject_after_version(raw_frag, inject)
		# Agent deposit passes carry a custom vertex stage (gl_VertexIndex scatter); the
		# same UBO/defines are injected into it so the VS can read params + sample state.
		if is_custom_draw:
			vert_src = _inject_after_version(_load_vertex(ns, fn, prog), inject)
	var shader := _get_shader(cache_key, vert_src, frag_src)
	if not shader.is_valid():
		return false

	# Resolve every output to its write RID, in declaration order (= shader layout(location=i)).
	# Double-buffered surfaces render into the current WRITE buffer; everything else flat.
	var outputs: Dictionary = p.get("outputs", {})
	var out_rids := []
	var output_size := screen
	for k in outputs:
		var output_id := str(outputs[k])
		var rid := _resolve_write(output_id)
		if not rid.is_valid():
			var miss := "pass output texture missing: " + output_id
			push_error(miss)
			last_shader_diagnostic = _shader_diag.make({
				"code": ShaderDiagnostics.DIAGNOSTIC_CODES["MISSING_SOURCE"],
				"stage": "missing-source",
				"program": str(p.get("progName", p.get("func", ""))),
				"detail": miss,
			})
			return false
		out_rids.append(rid)
		output_size = _tex_dims.get(output_id, screen)
	if out_rids.is_empty():
		return false
	var framebuffer_rids := out_rids.duplicate()
	var is_mesh := draw_mode == "triangles"
	if is_mesh:
		framebuffer_rids.append(_depth_texture(output_size))
	var fb := rd.framebuffer_create(framebuffer_rids)
	if not fb.is_valid():
		var fbmsg := "framebuffer creation failed: " + cache_key + " attachments=" + str(out_rids.size())
		push_error(fbmsg)
		last_shader_diagnostic = _shader_diag.make({
			"code": ShaderDiagnostics.DIAGNOSTIC_CODES["PIPELINE"],
			"backend": "renderingdevice",
			"stage": "framebuffer",
			"program": cache_key,
			"detail": fbmsg,
		})
		return false
	var fb_format := rd.framebuffer_get_format(fb)
	var n_attach := out_rids.size()
	var primitive := RenderingDevice.RENDER_PRIMITIVE_POINTS if draw_mode == "points" \
		else RenderingDevice.RENDER_PRIMITIVE_TRIANGLES
	var blend_spec := _resolve_blend(p)
	var vfmt := _vfmt_empty if is_custom_draw else _vfmt
	var pipeline := _get_pipeline(cache_key, shader, fb_format, n_attach, primitive, blend_spec, vfmt, is_mesh)
	if not pipeline.is_valid():
		# _get_pipeline recorded a minimal ERR_PIPELINE_CREATE diagnostic; this
		# OVERWRITES last_shader_diagnostic with the fuller record (same code,
		# detail now carries the actual per-attachment texture formats) so the
		# harness side-car quotes the enriched failure. Then bail instead of
		# binding a dead pipeline into a doomed draw list. The transient
		# framebuffer is released before bailing.
		var fmts := PackedStringArray()
		for rid in out_rids:
			# texture_get_format returns an RDTextureFormat struct, not a
			# DataFormat int; print its .format so the attachment DataFormats
			# are readable instead of object reprs.
			fmts.append(str(rd.texture_get_format(rid).format))
		var rich := ("render pipeline creation failed: " + cache_key
			+ " fb_format=" + str(fb_format)
			+ " attachment_formats=" + " ".join(fmts))
		push_error(rich)
		last_shader_diagnostic = _shader_diag.make({
			"code": ShaderDiagnostics.DIAGNOSTIC_CODES["PIPELINE"],
			"backend": "renderingdevice",
			"stage": "pipeline",
			"program": cache_key,
			"detail": rich,
		})
		rd.free_rid(fb)
		return false

	var set0_uniforms := []
	var ubo := RID()
	if ptype == "blit":
		var src_id := str(p.get("inputs", {}).get("src", "none"))
		var su := RDUniform.new()
		su.uniform_type = RenderingDevice.UNIFORM_TYPE_SAMPLER_WITH_TEXTURE
		su.binding = 0
		# Mipmapped inputs sample through the mipmap-capable sampler
		# (reference legacyDefault 'mipmap' for textures with a mip chain).
		# _tex_mip is keyed by texId — select via the resolved READ texId
		# (_read_tex_id), not _resolve_read's RID.
		var blit_read_id := _read_tex_id(src_id)
		su.add_id(_mip_sampler if _tex_mip.get(blit_read_id, 1) > 1 else _sampler)
		su.add_id(_resolve_read(src_id))
		set0_uniforms.append(su)
	else:
		var ubytes := _pack_pass(p)
		if ubytes.is_empty():
			rd.free_rid(fb)
			return false
		ubo = rd.uniform_buffer_create(ubytes.size(), ubytes)
		var u0 := RDUniform.new()
		u0.uniform_type = RenderingDevice.UNIFORM_TYPE_UNIFORM_BUFFER
		u0.binding = 0
		u0.add_id(ubo)
		set0_uniforms.append(u0)
		# Bind set-0 samplers BY NAME to the shader's declared bindings. A pass may list
		# more inputs than the shader uses (e.g. cellularAutomata's render pass lists 4,
		# uses 1); the SPIR-V compiler strips the unused ones, so we bind exactly the
		# declared+surviving samplers. "none"/missing inputs resolve to the black texture.
		# Deposit samplers (xyzTex/rgbaTex) live in the VERTEX stage, so parse BOTH sources.
		var inputs: Dictionary = p.get("inputs", {})
		for s in _samplers_for(cache_key, frag_src + "\n" + vert_src):
			var tid := str(inputs.get(s["name"], "none"))
			var u := RDUniform.new()
			u.uniform_type = RenderingDevice.UNIFORM_TYPE_SAMPLER_WITH_TEXTURE
			u.binding = int(s["binding"])
			# Mipmapped inputs sample through the mipmap-capable sampler
			# (reference legacyDefault 'mipmap' for textures with a mip chain).
			# _tex_mip is keyed by texId — select via the resolved READ texId.
			var read_id := _read_tex_id(tid)
			# External canvas textures use LINEAR min/mag filtering in the reference.
			# Effect render targets retain NEAREST.
			var external_canvas: bool = s["name"] == "textTex" or s["name"] == "overlayTex"
			u.add_id(_mip_sampler if external_canvas or _tex_mip.get(read_id, 1) > 1 else _sampler)
			u.add_id(_resolve_read(tid))
			set0_uniforms.append(u)
	var set0 := _create_uniform_set(set0_uniforms, shader, fb, ubo, cache_key)
	if not set0.is_valid():
		return false

	var has_viewport: bool = p.get("viewport") is Dictionary
	var viewport_region := Rect2()
	var full_region := Rect2(Vector2.ZERO, Vector2(output_size))
	if has_viewport:
		var vp := resolve_pass_viewport(p["viewport"], screen.x, screen.y, _resolved_pass_uniforms(p))
		p["viewportResolved"] = vp
		viewport_region = Rect2(float(vp["x"]), float(vp["y"]), float(vp["w"]), float(vp["h"]))

	# Custom draws and viewport passes without `clear: true` preserve the
	# previous attachment contents: point/billboard deposits accumulate, mesh
	# triangles draw over their preceding background clear pass, and partial
	# viewport passes leave pixels outside the viewport untouched. When a
	# viewport pass explicitly sets `clear: true` with a sub-region, clear the
	# full framebuffer first so Vulkan and Metal both clear outside the region.
	var clears := PackedColorArray()
	for _i in n_attach:
		clears.append(Color(0, 0, 0, 0))
	var explicit_clear := bool(p.get("clear", false))
	var empty_viewport := has_viewport and (viewport_region.size.x <= 0.0 or viewport_region.size.y <= 0.0)
	if has_viewport and explicit_clear and (empty_viewport or viewport_region != full_region):
		var cdl := rd.draw_list_begin(fb, RenderingDevice.DRAW_CLEAR_COLOR_ALL, clears)
		if cdl == -1:
			var cdlmsg := "draw_list_begin clear failed (-1): " + cache_key
			push_error(cdlmsg)
			last_shader_diagnostic = _shader_diag.make({
				"code": ShaderDiagnostics.DIAGNOSTIC_CODES["DRAW_LIST"],
				"backend": "renderingdevice",
				"stage": "draw",
				"program": cache_key,
				"detail": cdlmsg,
			})
			rd.free_rid(fb)
			rd.free_rid(set0)
			if ubo.is_valid():
				rd.free_rid(ubo)
			return false
		rd.draw_list_end()
	if empty_viewport:
		rd.free_rid(fb)
		rd.free_rid(set0)
		if ubo.is_valid():
			rd.free_rid(ubo)
		return true

	var dl: int
	if is_custom_draw:
		var draw_flags := RenderingDevice.DRAW_CLEAR_DEPTH if is_mesh else 0
		if has_viewport and explicit_clear and viewport_region == full_region:
			dl = rd.draw_list_begin(
				fb, draw_flags | RenderingDevice.DRAW_CLEAR_COLOR_ALL, clears, 1.0, 0, viewport_region)
		else:
			dl = rd.draw_list_begin(fb, draw_flags, PackedColorArray(), 1.0, 0, viewport_region)
	elif has_viewport:
		if explicit_clear and viewport_region == full_region:
			dl = rd.draw_list_begin(fb, RenderingDevice.DRAW_CLEAR_COLOR_ALL, clears, 1.0, 0, viewport_region)
		else:
			dl = rd.draw_list_begin(fb, 0, PackedColorArray(), 1.0, 0, viewport_region)
	else:
		dl = rd.draw_list_begin(fb, RenderingDevice.DRAW_CLEAR_COLOR_ALL, clears)
	if dl == -1:
		# draw_list_begin returns -1 on failure (validation/format rejection on
		# some drivers); every draw_list_* call would then be a silent no-op and
		# the surface would read back all-zero. Name it instead.
		var dlmsg := "draw_list_begin failed (-1): " + cache_key
		push_error(dlmsg)
		last_shader_diagnostic = _shader_diag.make({
			"code": ShaderDiagnostics.DIAGNOSTIC_CODES["DRAW_LIST"],
			"backend": "renderingdevice",
			"stage": "draw",
			"program": cache_key,
			"detail": dlmsg,
		})
		# Release the transients created for this pass before bailing.
		rd.free_rid(fb)
		rd.free_rid(set0)
		if ubo.is_valid():
			rd.free_rid(ubo)
		return false
	rd.draw_list_bind_render_pipeline(dl, pipeline)
	rd.draw_list_bind_uniform_set(dl, set0, 0)
	if is_custom_draw:
		# Procedural draw: N (or N×6) vertices, no vertex buffer — gl_VertexIndex indexes
		# either agent state textures or mesh position/normal textures in the custom VS.
		var count := _resolve_count(p)
		if draw_mode == "billboards":
			count *= 6
		rd.draw_list_draw(dl, false, 1, count)
	else:
		rd.draw_list_bind_vertex_array(dl, _varr)
		rd.draw_list_draw(dl, false, 1)
	rd.draw_list_end()
	# Per-pass transients (framebuffer, uniform set, param UBO) are released
	# immediately: RenderingDevice defers the actual destruction until the
	# recorded commands complete, so this leaks nothing while keeping the
	# retained handle count flat across repeated frames and resizes.
	rd.free_rid(fb)
	rd.free_rid(set0)
	if ubo.is_valid():
		rd.free_rid(ubo)
	return true

# --- ping-pong resolution -------------------------------------------------

# Texture an input texId samples FROM. Double-buffered surfaces resolve to this frame's
# read buffer; "none"/unknown resolve to the black texture (reference BlackTex).
func _resolve_read(tex_id: String) -> RID:
	if tex_id == "none" or tex_id == "":
		return _black_tex
	if _pingpong.has(tex_id):
		return _record_rid(_textures[_frame_read[_pingpong[tex_id]]])
	if _textures.has(tex_id):
		return _record_rid(_textures[tex_id])
	return _black_tex

# texId of the buffer an input texId samples FROM ("" for none/unknown → black tex).
# Mirrors _resolve_read but returns the texId STRING so mipmap-sampler selection can
# key _tex_mip (texId -> level count) — _resolve_read's RID must not be used as a
# _tex_mip key (it would never match and the mip sampler would never be selected).
func _read_tex_id(tex_id: String) -> String:
	if tex_id == "none" or tex_id == "":
		return ""
	if _pingpong.has(tex_id):
		return str(_frame_read[_pingpong[tex_id]])
	if _textures.has(tex_id):
		return tex_id
	return ""

# Texture an output texId renders INTO. Double-buffered surfaces resolve to this frame's
# write buffer. Returns an invalid RID if the target is genuinely missing.
func _resolve_write(tex_id: String) -> RID:
	if _pingpong.has(tex_id):
		return _record_rid(_textures[_frame_write[_pingpong[tex_id]]])
	if _textures.has(tex_id):
		return _record_rid(_textures[tex_id])
	return RID()

# Declared set-0 samplers for an assembled shader, parsed once and cached by cache_key.
func _samplers_for(cache_key: String, frag_src: String) -> Array:
	if _samplers.has(cache_key):
		return _samplers[cache_key]
	var out := []
	for m in _sampler_re.search_all(frag_src):
		out.append({"name": m.get_string(2), "binding": int(m.get_string(1))})
	_samplers[cache_key] = out
	return out

# True if any pass reads a texId at or before the pass that first writes it — the read
# depends on a prior frame's content (feedback/state). Such graphs need a multi-frame
# settle. (Same-surface read+write in ONE pass also trips this; those are now double-
# buffered — see _pingpong_surfaces / the frame swap hooks below. Separate read/write
# passes, e.g. feedback's selfTex, work with persistent textures + the frame loop alone.)
func _has_feedback(graph: Dictionary) -> bool:
	var passes = graph.get("passes", [])
	var first_write := {}
	for i in passes.size():
		for k in passes[i].get("outputs", {}):
			var t := str(passes[i]["outputs"][k])
			if not first_write.has(t):
				first_write[t] = i
	for i in passes.size():
		for k in passes[i].get("inputs", {}):
			var t := str(passes[i]["inputs"][k])
			if t != "none" and first_write.has(t) and i <= first_write[t]:
				return true
	return false

# reference Pipeline.simulationTextureKey: a global surface keys by its bare
# name, and mesh attribute surfaces never hold simulation state.
func _simulation_texture_key(tex_id) -> String:
	if not (tex_id is String):
		return ""
	var id: String = tex_id
	if not id.begins_with("global_"):
		return id
	var name := id.substr("global_".length())
	if _mesh_attribute_re == null:
		_mesh_attribute_re = RegEx.create_from_string("^mesh\\d+_(positions|normals|uvs)$")
	if _mesh_attribute_re.search(name) != null:
		return ""
	return "global:" + name

# The texture ids a pass writes (reference `pass.outputs || pass.storageTextures`).
static func _pass_output_ids(p: Dictionary) -> Array:
	var outputs = p.get("outputs")
	if not (outputs is Dictionary):
		outputs = p.get("storageTextures")
	var ids := []
	if outputs is Dictionary:
		for k in outputs:
			ids.append(outputs[k])
	return ids

static func _is_numeric_zero(value) -> bool:
	return (value is int or value is float) and float(value) == 0.0

# reference Pipeline.viewportCoversOutputs: a viewport at the origin whose size
# equals every output's size writes the whole of each output.
func _viewport_covers_outputs(p: Dictionary, uniforms: Dictionary, textures: Dictionary) -> bool:
	var viewport = p.get("viewport")
	if not (viewport is Dictionary):
		return false
	if not _is_numeric_zero(0 if viewport.get("x") == null else viewport.get("x")) \
			or not _is_numeric_zero(0 if viewport.get("y") == null else viewport.get("y")):
		return false
	var width_spec = viewport.get("width") if viewport.get("width") != null else viewport.get("w")
	var height_spec = viewport.get("height") if viewport.get("height") != null else viewport.get("h")
	if width_spec == null or height_spec == null:
		return false
	var scoped := uniforms.duplicate()
	var pass_uniforms = p.get("uniforms")
	if pass_uniforms is Dictionary:
		scoped.merge(pass_uniforms, true)
	var width := _resolve_dim(width_spec, screen.x, scoped)
	var height := _resolve_dim(height_spec, screen.y, scoped)
	var outputs := _pass_output_ids(p)
	if outputs.is_empty():
		return false
	for id in outputs:
		var spec = textures.get(id) if id is String else null
		if not (spec is Dictionary):
			return false
		if _resolve_dim(spec.get("width", "screen"), screen.x, uniforms) != width \
				or _resolve_dim(spec.get("height", "screen"), screen.y, uniforms) != height:
			return false
	return true

# reference Pipeline.analyzeSimulation. A texture that a frame reads before its
# definite write, and writes in that frame, is simulation state. Its writers,
# its earlier readers, and every earlier pass they depend on are step passes:
# they run once per due simulation step. Every other pass runs once per render,
# and the passes from the first scene colour reader on draw the scene last.
# The reference's per-phase surface swaps have no Godot counterpart: every
# double-buffered surface here keeps its final frame bindings (_end_frame),
# which is the case the reference's swapPhaseSurfaces leaves alone.
# Returns {"error": message} for a step pass that samples a mipmapped texture.
func analyze_simulation(graph: Dictionary) -> Dictionary:
	var passes: Array = graph.get("passes", [])
	var textures: Dictionary = graph.get("textures") if graph.get("textures") is Dictionary else {}
	var uniforms := {}
	for p in passes:
		var pass_uniforms = p.get("uniforms")
		if pass_uniforms is Dictionary:
			uniforms.merge(pass_uniforms, true)
	var reads := []
	var writes := []
	var definite := []
	for p in passes:
		var outputs := []
		for id in _pass_output_ids(p):
			var key := _simulation_texture_key(id)
			if key != "" and not outputs.has(key):
				outputs.append(key)
		var inputs := {}
		var pass_inputs = p.get("inputs")
		if pass_inputs is Dictionary:
			for k in pass_inputs:
				var key := _simulation_texture_key(pass_inputs[k])
				if key != "":
					inputs[key] = true
		var partial_viewport: bool = _js_truthy(p.get("viewport")) and not _js_truthy(p.get("clear")) \
			and not _viewport_covers_outputs(p, uniforms, textures)
		var partial: bool = _js_truthy(p.get("drawMode")) or _js_truthy(p.get("blend")) or partial_viewport
		if partial:
			for key in outputs:
				inputs[key] = true
		reads.append(inputs)
		writes.append(outputs)
		definite.append(not _js_truthy(p.get("conditions")) and not partial)
	var definitely_written := {}
	var written := {}
	var read_before_write := {}
	for i in passes.size():
		for key in reads[i]:
			if definitely_written.has(key):
				continue
			if not read_before_write.has(key):
				read_before_write[key] = []
			read_before_write[key].append(i)
		for key in writes[i]:
			written[key] = true
			if definite[i]:
				definitely_written[key] = true
	var state_keys := {}
	for key in read_before_write:
		if written.has(key):
			state_keys[key] = true
	var step_passes := {}
	for i in passes.size():
		for key in writes[i]:
			if state_keys.has(key):
				step_passes[i] = true
				break
	for key in state_keys:
		for reader in read_before_write[key]:
			step_passes[reader] = true
	var changed := not step_passes.is_empty()
	while changed:
		changed = false
		for member in step_passes.keys():
			for j in range(member):
				if step_passes.has(j):
					continue
				var depends := false
				for key in writes[j]:
					if reads[member].has(key) or writes[member].has(key):
						depends = true
						break
				if not depends:
					for key in writes[member]:
						if reads[j].has(key):
							depends = true
							break
				if depends:
					step_passes[j] = true
					changed = true
	for i in step_passes:
		var pass_inputs = passes[i].get("inputs")
		if not (pass_inputs is Dictionary):
			continue
		for k in pass_inputs:
			var id = pass_inputs[k]
			var spec = textures.get(id) if id is String else null
			if spec is Dictionary and spec.get("mipmaps") is bool and spec.get("mipmaps"):
				return {"error": "Pass %s is a simulation step that samples the mipmapped texture %s; its mips regenerate once a render, not once a step" % [str(passes[i].get("id")), id]}
	var scene_draw_passes := {}
	var first_scene := -1
	for i in passes.size():
		var pass_inputs = passes[i].get("inputs")
		if pass_inputs is Dictionary and pass_inputs.values().has("scene_color"):
			first_scene = i
			break
	if first_scene >= 0:
		for i in range(first_scene, passes.size()):
			if not step_passes.has(i):
				scene_draw_passes[i] = true
	return {"stepPasses": step_passes, "stateKeys": state_keys, "sceneDrawPasses": scene_draw_passes}

# reference isLegacy1xEdition(graph): a graph compiled for the 1.x shader
# edition. Exported graphs carry the pragma string, compiled graphs its fields.
func _is_legacy_1x_graph(graph: Dictionary) -> bool:
	var shaders = graph.get("shaders")
	if shaders is String:
		if _legacy_pragma_re == null:
			_legacy_pragma_re = RegEx.create_from_string("^1(?:\\.(?:0|[1-9][0-9]*)){0,2}$")
		return _legacy_pragma_re.search(shaders) != null
	return ShadersPragma.is_legacy_1x_edition(graph)

# reference Pipeline.hasSimulation.
func has_simulation(graph: Dictionary, plan: Dictionary) -> bool:
	if _is_legacy_1x_graph(graph):
		return false
	return not (plan.get("stepPasses", {}) as Dictionary).is_empty()

# The passes one simulation render runs, in order, each with the engine time,
# deltaTime and frame it reads (reference Pipeline.advance and draw): every
# due step runs the step passes at the step's time, then the other passes and
# the scene passes run once at the render time.
func simulation_schedule(plan: Dictionary, pass_count: int, normalized_time: float,
		frame: int) -> Array:
	var result: Dictionary = _simulation_clock.advance(normalized_time, true)
	var steps: Array = result["steps"]
	var first_frame: int = _simulation_clock.steps_since_start() - steps.size()
	var step_passes: Dictionary = plan["stepPasses"]
	var scene_passes: Dictionary = plan["sceneDrawPasses"]
	var schedule := []
	for index in steps.size():
		var step_time: float = _simulation_clock.step_time(steps[index])
		for i in pass_count:
			if step_passes.has(i):
				schedule.append([i, step_time, _simulation_clock.step_size(), first_frame + index])
	for i in pass_count:
		if not step_passes.has(i) and not scene_passes.has(i):
			schedule.append([i, normalized_time, float(result["deltaTime"]), frame])
	for i in pass_count:
		if scene_passes.has(i):
			schedule.append([i, normalized_time, float(result["deltaTime"]), frame])
	return schedule

# One graph pass with its repeats (reference executeGraphPass).
func _run_graph_pass(p: Dictionary) -> void:
	if _should_skip_pass(p):
		_passes_skipped += 1
		return
	_passes_executed += 1
	var rc := _repeat_count(p)
	for _iter in rc:
		if not execute_pass(p):
			_passes_executed -= 1
			continue
		_update_frame_bindings(p)
		if rc > 1:
			_adopt_iteration_bindings(p)

# Run one scheduled render of a simulation graph inside the open frame.
func _run_simulation_render(graph: Dictionary, plan: Dictionary, normalized_time: float,
		frame: int) -> void:
	var passes: Array = graph.get("passes", [])
	for entry in simulation_schedule(plan, passes.size(), normalized_time, frame):
		_time = entry[1]
		_delta_time = entry[2]
		_frame_index = entry[3]
		_run_graph_pass(passes[entry[0]])

func _update_render_time(normalized_time: float) -> void:
	_delta_time = normalized_time - _time if _has_time_reference else 0.0
	if _delta_time < 0.0:
		_delta_time += 1.0
	_time = normalized_time
	_has_time_reference = true

func render(graph: Dictionary, normalized_time: float = 0.25, presentation_timestamp: float = -1.0) -> void:
	if _closed:
		push_error("Noisemaker backend is closed")
		return
	apply_legacy_edition(graph)
	_update_render_time(normalized_time)
	allocate_textures(graph)
	# A simulation graph runs on the fixed-step clock from freshly allocated
	# surfaces: the first render takes one step and later renders at the same
	# time take none (reference Pipeline.render -> advance/draw).
	var plan := analyze_simulation(graph)
	if plan.has("error"):
		push_error("[nm_backend] " + str(plan["error"]))
		return
	var simulation := has_simulation(graph, plan)
	_simulation_clock.reset()
	# Feedback/state graphs (read-before-write, or any double-buffered surface) need the
	# reference's settle count (8 frames at the pinned time, reference/04 §10). Otherwise a
	# single deterministic pass.
	var frames := 8 if (_has_feedback(graph) or not _pingpong.is_empty()) else 1
	_passes_executed = 0
	_passes_skipped = 0
	for _frame in frames:
		if _frame > 0:
			_update_render_time(normalized_time)
		_begin_frame()
		if simulation:
			_run_simulation_render(graph, plan, normalized_time, _frame)
			_time = normalized_time
			_generate_mipmaps()
			_end_frame()
			continue
		for p in graph.get("passes", []):
			if _should_skip_pass(p):
				_passes_skipped += 1
				continue
			_passes_executed += 1
			# A pass may repeat within the frame (reference §10.5, e.g. reactionDiffusion's
			# `repeat: "iterations"` solver). Each iteration ping-pongs so it reads the prior
			# iteration's output (§10.6) — distinct from the within-frame and end-of-frame swaps.
			var rc := _repeat_count(p)
			for _iter in rc:
				if not execute_pass(p):
					# execute_pass failed (missing shader/output, dead
					# framebuffer/pipeline/draw list) and recorded a diagnostic;
					# it drew nothing, so don't count it as executed.
					_passes_executed -= 1
					continue
				_update_frame_bindings(p)
				if rc > 1:
					_adopt_iteration_bindings(p)
		# Regenerate mip chains of mipmapped textures from this frame's level-0
		# contents (reference Pipeline.render -> backend.generateMipmaps).
		_generate_mipmaps()
		_end_frame()
	rd.submit()
	rd.sync()
	_submit_render_surface(presentation_timestamp)

# Timed multi-sample render for stateful sims (reference 30s/5s sampling). Steps a real
# per-frame deltaTime (1/600 normalized = one 60fps frame in the 10s loop) so fluid/feedback
# sims evolve independently of wall-clock timing.
# Snapshots the render surface every `sample_every` frames; returns the sampled Images in order.
func render_samples(graph: Dictionary, total_frames: int, sample_every: int) -> Array:
	if _closed:
		push_error("Noisemaker backend is closed")
		return []
	apply_legacy_edition(graph)
	allocate_textures(graph)
	var plan := analyze_simulation(graph)
	if plan.has("error"):
		push_error("[nm_backend] " + str(plan["error"]))
		return []
	var simulation := has_simulation(graph, plan)
	_simulation_clock.reset()
	var dt := 1.0 / 600.0
	var samples := []
	for frame in range(1, total_frames + 1):
		_time = fposmod(float(frame) * dt, 1.0)
		_has_time_reference = true
		_delta_time = dt
		_frame_index = frame
		_begin_frame()
		if simulation:
			var render_time := _time
			_run_simulation_render(graph, plan, render_time, frame)
			_time = render_time
		else:
			for p in graph.get("passes", []):
				if _should_skip_pass(p):
					continue
				var rc := _repeat_count(p)
				for _iter in rc:
					if not execute_pass(p):
						continue
					_update_frame_bindings(p)
					if rc > 1:
						_adopt_iteration_bindings(p)
		# Regenerate mip chains of mipmapped textures from this frame's level-0
		# contents (reference Pipeline.render -> backend.generateMipmaps).
		_generate_mipmaps()
		_end_frame()
		# Submit/sync each frame: keeps command buffers small (a 40-iteration nsPressure
		# solve over hundreds of accumulated frames would otherwise overflow one buffer) and
		# serializes frame N before N+1. Determinism comes from correct ping-pong pairs
		# (see _pingpong_surfaces), not from batching.
		rd.submit()
		rd.sync()
		_submit_render_surface(float(frame) * (1000.0 / 60.0))
		if frame % sample_every == 0:
			samples.append(_snapshot_surface())
	return samples


func _submit_render_surface(presentation_timestamp: float) -> void:
	# Resolve the ACTIVE read half: a double-buffered render surface has no flat
	# _textures[render_surface_tex] entry to submit.
	var surface := _render_surface_rid()
	if not surface.is_valid():
		return
	var timestamp := presentation_timestamp
	if timestamp < 0.0:
		timestamp = float(Time.get_ticks_usec()) / 1000.0
	sink_manager.submit(surface, timestamp)

# reference Pipeline.shouldSkipPass: a pass with conditions.{skipIf|runIf}:[{uniform,equals}]
# runs conditionally on a resolved uniform. skipIf -> skip when ANY matches; runIf -> skip
# when ANY does NOT match. The condition value resolves from the pass's flattened uniforms
# (the compiler bakes every global's resolved value into pass.uniforms), with the effect-def
# global default as fallback.
#
# As of reference 0ed489ec, expander.js sets `conditions: passDef.conditions` on every graph
# pass it builds (pointsRender/pointsBillboardRender's per-viewMode deposit variants, and
# pointsBillboardRender's `deposit` (additive) vs `deposit_alpha` (premult-over) blendMode
# split, are what actually exercises this) — expander.gd mirrors that, so `p["conditions"]` IS
# populated at runtime for any effect whose definition carries one.
func _condition_value(p: Dictionary, name: String):
	var u: Dictionary = p.get("uniforms", {})
	if u.has(name):
		var specs: Dictionary = p.get("uniformSpecs", {})
		return resolve_uniform_value(u[name], _time, specs.get(name), not _sizes_texture(p, name))
	var def := _load_effect_def(str(p.get("namespace")), str(p.get("func")))
	var globals: Dictionary = def.get("globals", {})
	if globals.has(name) and globals[name] is Dictionary and globals[name].has("default"):
		return globals[name]["default"]
	return null

func _cond_equals(a, b) -> bool:
	# Compare loosely across the int/float/bool the JSON/compiler may produce.
	if typeof(a) == TYPE_BOOL or typeof(b) == TYPE_BOOL:
		return bool(a) == bool(b)
	if (typeof(a) == TYPE_INT or typeof(a) == TYPE_FLOAT) and (typeof(b) == TYPE_INT or typeof(b) == TYPE_FLOAT):
		return is_equal_approx(float(a), float(b))
	return a == b

func _should_skip_pass(p: Dictionary) -> bool:
	var cond = p.get("conditions", null)
	if not (cond is Dictionary):
		return false
	var skip_if = cond.get("skipIf", null)
	if skip_if is Array:
		for c in skip_if:
			if c is Dictionary and _cond_equals(_condition_value(p, str(c.get("uniform"))), c.get("equals")):
				return true
	var run_if = cond.get("runIf", null)
	if run_if is Array:
		for c in run_if:
			if c is Dictionary and not _cond_equals(_condition_value(p, str(c.get("uniform"))), c.get("equals")):
				return true
	return false

# reference §10.5 resolveRepeatCount: no repeat -> 1; number -> max(1,floor); string ->
# look it up in the pass uniforms (the iteration count is a pass uniform, e.g. iterations=8).
func _repeat_count(p: Dictionary) -> int:
	var r = p.get("repeat", null)
	if r == null:
		return 1
	if typeof(r) == TYPE_FLOAT or typeof(r) == TYPE_INT:
		return max(1, int(floor(float(r))))
	if typeof(r) == TYPE_STRING:
		var u: Dictionary = p.get("uniforms", {})
		if u.has(r):
			var specs: Dictionary = p.get("uniformSpecs", {})
			var v = resolve_uniform_value(u[r], _time, specs.get(r), not _sizes_texture(p, r))
			if typeof(v) == TYPE_FLOAT or typeof(v) == TYPE_INT:
				return max(1, int(floor(float(v))))
	return 1

# reference §10.6 adoptIterationBindings (formerly swapIterationBuffers -- reference
# commits d3453b55, af9298ad): between iterations of a repeated pass, ADOPT the
# frame-local ping-pong bindings that _update_frame_bindings() already advanced for
# this iteration into the cross-frame surface record, so end-of-frame persistence and
# the surface read/write fallback stay consistent. Do NOT recompute the swap from the
# surface record here: a preceding non-repeat pass (e.g. a seed pass) advances only
# the frame-local maps, so the surface record can be stale on the first iteration, and
# re-deriving from it would clobber the correct binding.
func _adopt_iteration_bindings(p: Dictionary) -> void:
	for k in p.get("outputs", {}):
		var t := str(p["outputs"][k])
		if not _pingpong.has(t):
			continue
		var bare: String = _pingpong[t]
		var rec: Dictionary = _surfaces[bare]
		if _frame_read.has(bare):
			rec["read"] = _frame_read[bare]
		if _frame_write.has(bare):
			rec["write"] = _frame_write[bare]

# reference/04 §10 step 4 / BeginFrame: seed each surface's read/write bindings from its
# record at the start of the frame.
func _begin_frame() -> void:
	for bare in _surfaces:
		_frame_read[bare] = _surfaces[bare]["read"]
		_frame_write[bare] = _surfaces[bare]["write"]

# Within-frame ping-pong (reference §10.2): after a pass writes a double-buffered surface,
# subsequent reads see the just-written buffer and the next write targets the old read
# buffer. Keyed on outputs only.
func _update_frame_bindings(p: Dictionary) -> void:
	for k in p.get("outputs", {}):
		var t := str(p["outputs"][k])
		if not _pingpong.has(t):
			continue
		var bare: String = _pingpong[t]
		if not _frame_write.has(bare):
			continue
		var write_id = _frame_write[bare]
		var cur_read = _frame_read.get(bare, null)
		_frame_read[bare] = write_id
		if cur_read != null:
			_frame_write[bare] = cur_read

# End-of-frame swap (reference §10.7): state surfaces, graph feedback surfaces
# (read-before-write, _feedback_persist) and explicitly persistent surfaces
# persist their final frame bindings (the sim continues from the latest
# buffers — NO toggle, even when an intervening write pass was skipped);
# display surfaces toggle read<->write. (Per-iteration binding adoption for
# repeat>1 passes: see _adopt_iteration_bindings — reactionDiffusion's
# `repeat: "iterations"` solver pass.)
func _end_frame() -> void:
	for bare in _surfaces:
		var rec: Dictionary = _surfaces[bare]
		if _is_state_surface(bare) or _feedback_persist.has(bare):
			if _frame_read.has(bare) and _frame_write.has(bare):
				rec["read"] = _frame_read[bare]
				rec["write"] = _frame_write[bare]
		else:
			var tmp = rec["read"]
			rec["read"] = rec["write"]
			rec["write"] = tmp

# reference §10.7 isStateSurface (case-sensitive): exact/suffix xyz|vel|rgba|trail, the
# substring state/State, or ^(xyz|vel|rgba|points_trail)_node_\d+$. State surfaces persist
# across frames (sims/particles); display surfaces double-buffer with a per-frame toggle.
func _is_state_surface(name: String) -> bool:
	if name == "":
		return false
	if name == "xyz" or name == "vel" or name == "rgba" or name == "trail":
		return true
	if name.ends_with("_xyz") or name.ends_with("_vel") or name.ends_with("_rgba") or name.ends_with("_trail"):
		return true
	if name.find("state") >= 0 or name.find("State") >= 0:
		return true
	return _state_node_re.search(name) != null

# Snapshot the current render surface to an 8-bit Image (per-sample / per-frame capture).
func _snapshot_surface() -> Image:
	var surface_tex := _render_surface_read_tex_id()
	if surface_tex == "" or not _textures.has(surface_tex):
		return null
	var bytes := rd.texture_get_data(_textures[surface_tex], 0)
	# Read the render surface in its ACTUAL format. User surfaces (o0/o1) are rgba8 like the
	# reference; declared HDR surfaces are rgba16f. Misreading rgba8 bytes as half-float is
	# garbage, so pick the Image format from the tracked RD format. A double-buffered read
	# half records its format under the parent surface id (see _mip_owner_tex).
	var rdfmt := int(_tex_fmt.get(_mip_owner_tex(surface_tex), _data_format("rgba16f")))
	var img_fmt := Image.FORMAT_RGBAH
	if rdfmt == RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM:
		img_fmt = Image.FORMAT_RGBA8
	elif rdfmt == RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT:
		img_fmt = Image.FORMAT_RGBAF
	var src := Image.create_from_data(screen.x, screen.y, false, img_fmt, bytes)
	# Single global Y reconciliation (present point, like the Unity NMBlit flip): the
	# webgl2/GLSL golden is bottom-left flipped to a top-down PNG; our pipeline is
	# uniformly top-left, so the result is one vertical flip away.
	src.flip_y()
	# rgba8 surfaces are already 8-bit — return directly. For half/float surfaces, save_png
	# clobbers alpha to opaque, so quantize to 8-bit ourselves (round, clamp, NO sRGB),
	# preserving alpha and matching the reference's round(v*255).
	if img_fmt == Image.FORMAT_RGBA8:
		return src
	var out := Image.create(screen.x, screen.y, false, Image.FORMAT_RGBA8)
	# Reference capture quantizes the float readback with Math.round(v*255) (JS,
	# half-up). Godot's Image.set_pixel on RGBA8 TRUNCATES (v*255.0 -> uint8, e.g.
	# 0.5 -> 127, 0.253 -> 64), which biased every candidate PNG 1 LSB low on ~half
	# the pixels (the bias amplified through the height grid + perspective
	# projection into 243 max-abs-diff point flips). Quantize by hand with
	# round(v*255 + 0.5) in float64 (GDScript floats), matching the reference's
	# Math.round on the half-precision readback exactly.
	var w := screen.x
	var h := screen.y
	var qbytes := PackedByteArray()
	qbytes.resize(w * h * 4)
	var idx := 0
	for y in h:
		for x in w:
			var c := src.get_pixel(x, y)
			qbytes[idx] = _capture_byte(c.r)
			qbytes[idx + 1] = _capture_byte(c.g)
			qbytes[idx + 2] = _capture_byte(c.b)
			qbytes[idx + 3] = _capture_byte(c.a)
			idx += 4
	out = Image.create_from_data(w, h, false, Image.FORMAT_RGBA8, qbytes)
	return out

# JS Math.round(v*255) semantics for the reference's capture: half-up in f64,
# clamped to [0,255] exactly like the reference's Math.max(0, Math.min(255, .)).
static func _capture_byte(v: float) -> int:
	# Clamp in float BEFORE the int conversion. floori() saturates to INT64_MIN once
	# v * 255.0 + 0.5 exceeds 2^63 (any v > ~3.6e16, reachable on the rgba32f readback
	# path), which would then be clamped to 0 instead of the reference's 255.
	# is_nan() is explicit because the reference writes Math.round(NaN) into a byte
	# buffer, which stores 0.
	if is_nan(v):
		return 0
	return clampi(floori(clampf(v, 0.0, 1.0) * 255.0 + 0.5), 0, 255)

func save_surface_png(path: String) -> bool:
	var img := _snapshot_surface()
	if img == null:
		push_error("render surface missing: " + render_surface_tex)
		return false
	img.save_png(path)
	return true
