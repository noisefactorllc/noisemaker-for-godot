# expander.gd — expands the logical graph (validator plans) into a render graph (passes). Port of
# the REFERENCE shaders/src/runtime/expander.js (cross-checked vs noisemaker-for-unity Expander.cs).
# Sources: upstream noisemaker + noisemaker-for-unity ONLY.
#
# expand(compilation_result, options) -> {passes, errors, programs, textureSpecs, renderSurface,
# mediaSteps}.
# Threads the current 2D/3D/geo/agent input texture through each chain, expands each effect def's
# passes/textures/globals into concrete passes with resolved inputs/outputs/uniforms, scopes shared
# textures to the chain or particle pipeline, and expands classicNoisedeck palette indices.
#
# Instance-owned, constructed with an EffectRegistry (for get_effect + std enums). The per-plan
# scope context (_cur_particle_pipeline_id, _chain_scope_id) lives in instance vars so the scope
# helpers can read it (GDScript has no closures).
#
# NOTE: effect JSON defs carry no inline `shaders`, so the program-collection block is skipped and
# `programs` holds only the inline blit (shaders are loaded from files by the backend; passes still
# reference program names). All structural output is determined by the JSON passes/textures/globals.
extends RefCounted

const PaletteExpansion := preload("res://addons/noisemaker/compiler/graph/palette_expansion.gd")
const ShadersPragma := preload("res://addons/noisemaker/compiler/lang/shaders_pragma.gd")

const _GROUP_OWNER_ROLES := {"owner": true, "writer": true, "host-filled": true}
const _LEGACY_PARTICLE_SHARED_GLOBALS := ["global_xyz", "global_vel", "global_rgba"]

static func element_state_key(id_str: String, op: String) -> String:
	return "id_%s@%s" % [id_str, op]

static func element_identity(step: Dictionary):
	if step.get("idDuplicate", false):
		return null
	var args = step.get("args")
	if not (args is Dictionary):
		return null
	var raw_id = args.get("_id")
	if not (raw_id is String) or raw_id.is_empty():
		return null
	var scope = step.get("idScope")
	if scope is String and not scope.is_empty():
		return "%s/%s" % [scope, raw_id]
	return raw_id

const BLIT_FRAGMENT := """#version 300 es
            precision highp float;
            in vec2 v_texCoord;
            uniform sampler2D src;
            out vec4 fragColor;
            void main() {
                fragColor = texture(src, v_texCoord);
            }"""

const BLIT_WGSL := """
            struct FragmentInput {
                @builtin(position) position: vec4<f32>,
                @location(0) uv: vec2<f32>,
            }

            @group(0) @binding(0) var src: texture_2d<f32>;
            @group(0) @binding(1) var srcSampler: sampler;

            @fragment
            fn main(in: FragmentInput) -> @location(0) vec4<f32> {
                let uv = vec2<f32>(in.uv.x, 1.0 - in.uv.y);
                return textureSample(src, srcSampler, uv);
            }
        """

var reg
var _passes: Array
var _errors: Array
var _programs: Dictionary
var _texture_specs: Dictionary
var _texture_map: Dictionary
# Per-step external texture bindings (e.g. imageTex_step_0), one entry per texture id, so hosts
# can enumerate media texture ids without reproducing the numbering.
var _media_steps: Array
var _media_step_ids: Dictionary
# Volume handoffs: exported volume -> {param, value} of its producer's sizing uniform;
# reader sizing scope -> {surface, writer}; exported atlas -> source texture.
var _written_volumes: Dictionary
var _read_volumes: Dictionary
var _exported_textures: Dictionary
var _last_written_surface
var _enums_std: Dictionary
# per-plan scope context (read by the scope helpers)
var _cur_particle_pipeline_id
var _chain_scope_id: String
# Per-plan private-state scoping (reference expander.js collectGlobalTextureUsers):
# which distinct effect defs name each global_ texture, which effect defs already ran
# in this chain, who owns each chain-scoped sizing param, and the current node's
# owned textures / instance scope.
var _global_texture_users: Dictionary
var _seen_effects: Dictionary
var _size_param_owners: Dictionary
var _instance_scope_id: String
var _owned_textures: Dictionary
var _cur_node_id: String
# 2.x state scope, cooperating groups, _id keying, inline starters, particle surfaces
var _legacy_1x: bool = false
var _cur_effect_def: Dictionary = {}
var _cur_op_name: String = ""
var _cur_state_key = null
var _cur_state_id: String = ""
var _cur_creates_particles: bool = false
var _cur_particle_owner = null
var _cur_particle_height_tex = null
var _cur_particle_diffuse_tex = null
var _cur_particle_field_active: int = 0
var _cur_particle_diffuse_active: int = 0
var _chain_cooperating_groups: Dictionary = {}
var _claimed_private_globals: Dictionary = {}
var _element_keys: Dictionary = {}
var _step_state_keys: Dictionary = {}
var _cooperating_bindings: Array = []
# The current effect step's record in _step_state_keys ({op, state, shared?}), its element's
# state in _element_keys (or null), and its `_id:` identity (or null).
var _cur_step_record = null
var _cur_step_temp = null
var _cur_element_state = null
var _cur_identity = null
var _cur_inline_bound_inputs: Dictionary = {}
var _cur_step_volume_size_param: String = ""
var _cur_owns_volume_size: bool = false

var _surface_ref_re: RegEx
var _particle_tex_re: RegEx

func _init(registry) -> void:
	reg = registry
	_surface_ref_re = RegEx.new()
	_surface_ref_re.compile("^(?:o|vol|geo|xyz|vel|rgba)[0-7]$")
	_particle_tex_re = RegEx.new()
	_particle_tex_re.compile("^global_(xyz|vel|rgba|points_trail|life_data|[a-z]+_base_color)$")

# ---------------------------------------------------------------- helpers

func _register_passthrough(node_id: String, current_input, current_input3d, current_input_geo, current_input_xyz, current_input_vel, current_input_rgba) -> void:
	if current_input != null:
		_texture_map[node_id + "_out"] = current_input
	if current_input3d != null:
		_texture_map[node_id + "_out3d"] = current_input3d
	if current_input_geo != null:
		_texture_map[node_id + "_outGeo"] = current_input_geo
	if current_input_xyz != null:
		_texture_map[node_id + "_outXyz"] = current_input_xyz
	if current_input_vel != null:
		_texture_map[node_id + "_outVel"] = current_input_vel
	if current_input_rgba != null:
		_texture_map[node_id + "_outRgba"] = current_input_rgba

func _ensure_blit_program() -> void:
	if _programs.has("blit"):
		return
	_programs["blit"] = {"fragment": BLIT_FRAGMENT, "wgsl": BLIT_WGSL, "fragmentEntryPoint": "main"}

func _resolve_global_surface_ref(name: String) -> String:
	if name == "none":
		return "none"
	if name.begins_with("global_"):
		return name
	if _surface_ref_re.search(name) != null:
		return "global_" + name
	return name

# Resolve a dotted path against std enums only (reference expander resolveEnum).
# Mirror of JavaScript Number.isFinite: a number that is neither NaN nor infinite.
static func _is_finite_number(v) -> bool:
	return (v is int) or (v is float and is_finite(v))

# Mirror of expander.js vec3UniformRange: the per-component range of a vec3 parameter, for bound
# components. A scalar min or max applies to all three components, an array of three gives one per
# component. A parameter without a finite min and max for every component has no range (null).
static func _vec3_uniform_range(gdef: Dictionary):
	var lo = _vec3_range_components(gdef.get("min"))
	var hi = _vec3_range_components(gdef.get("max"))
	if lo == null or hi == null:
		return null
	return {"type": "vec3", "min": lo, "max": hi}

static func _vec3_range_components(bound):
	if _is_finite_number(bound):
		return [bound, bound, bound]
	if bound is Array and bound.size() == 3:
		for c in bound:
			if not _is_finite_number(c):
				return null
		return bound.duplicate()
	return null

func _resolve_enum(path: String):
	var parts := path.split(".")
	var node = _enums_std
	for part in parts:
		if node is Dictionary and node.has(part) and node[part] != null:
			node = node[part]
		else:
			return null
	if node is Dictionary and node.get("value") != null:
		return node["value"]
	return null

func _effective_cooperating_groups(effect_def: Dictionary, _op_name: String):
	var declared = effect_def.get("cooperatingGroups")
	if declared is Array:
		return declared
	var ns := str(effect_def.get("namespace", ""))
	if effect_def.has("tiling") or effect_def.has("loopLevel") or effect_def.has("format") or (ns != "points" and ns != "render"):
		return null
	var read_globals := {}
	var write_globals := {}
	var textures = effect_def.get("textures")
	if textures is Dictionary:
		for tex_name in textures:
			if str(tex_name).begins_with("global_"):
				write_globals[str(tex_name)] = true
	for out_key in ["outputXyz", "outputVel", "outputRgba"]:
		var out_name = effect_def.get(out_key)
		if out_name is String and out_name.begins_with("global_"):
			write_globals[out_name] = true
	var passes_arr = effect_def.get("passes")
	if passes_arr is Array:
		for p in passes_arr:
			if not (p is Dictionary):
				continue
			var p_in = p.get("inputs")
			if p_in is Dictionary:
				for ref in p_in.values():
					if ref is String and ref.begins_with("global_"):
						read_globals[ref] = true
			var p_out = p.get("outputs")
			if p_out is Dictionary:
				for ref in p_out.values():
					if ref is String and ref.begins_with("global_"):
						write_globals[ref] = true
	var all_globals := {}
	for g in read_globals:
		all_globals[g] = true
	for g in write_globals:
		all_globals[g] = true
	var groups: Array = []

	var particle_resources := {}
	var particle_has_write := false
	for name in _LEGACY_PARTICLE_SHARED_GLOBALS:
		if not all_globals.has(name):
			continue
		var r := read_globals.has(name)
		var w := write_globals.has(name)
		if w:
			particle_has_write = true
		particle_resources[name] = "read-write" if (r and w) else ("write" if w else "read")
	if not particle_resources.is_empty():
		var is_owner: bool = (textures is Dictionary and textures.has("global_xyz"))
		groups.append({
			"group": "particles",
			"role": "owner" if is_owner else ("reader-writer" if particle_has_write else "reader"),
			"resources": particle_resources,
		})

	if all_globals.has("global_accum"):
		var r := read_globals.has("global_accum")
		var w := write_globals.has("global_accum")
		groups.append({
			"group": "loop",
			"role": ("reader-writer" if r else "writer") if w else "reader",
			"resources": {"global_accum": "read-write" if (r and w) else ("write" if w else "read")},
		})

	var mesh_re := RegEx.new()
	mesh_re.compile("^global_mesh\\d+_(positions|normals)$")
	var mesh_resources := {}
	for name in all_globals:
		if mesh_re.search(str(name)) != null:
			mesh_resources[name] = "host-filled" if bool(effect_def.get("externalMesh", false)) else "read"
	if not mesh_resources.is_empty():
		groups.append({
			"group": "mesh",
			"role": "host-filled" if bool(effect_def.get("externalMesh", false)) else "reader",
			"resources": mesh_resources,
		})

	return groups if not groups.is_empty() else null

func _find_cooperating_group_resource(effect_def: Dictionary, tex_name: String, op_name: String):
	var groups = _effective_cooperating_groups(effect_def, op_name)
	if not (groups is Array):
		return null
	for entry in groups:
		if not (entry is Dictionary):
			continue
		var resources = entry.get("resources")
		if resources is Dictionary and resources.has(tex_name):
			return {
				"group": entry.get("group"),
				"role": entry.get("role"),
				"resourceRole": resources[tex_name],
			}
	return null

func _collect_chain_cooperating_groups(chain: Array, chain_scope_id: String) -> Dictionary:
	var groups := {}
	for step in chain:
		if not (step is Dictionary) or step.get("builtin") == true:
			continue
		var sargs = step.get("args")
		if sargs is Dictionary and sargs.get("_skip") == true:
			continue
		var op_name := str(step.get("op", ""))
		var effect_def = reg.get_effect(op_name)
		if not (effect_def is Dictionary):
			continue
		var declared = _effective_cooperating_groups(effect_def, op_name)
		if not (declared is Array):
			continue
		var ident = element_identity(step)
		var skey = element_state_key(ident, op_name) if ident != null else null
		for entry in declared:
			if not (entry is Dictionary) or entry.get("group") == "particles":
				continue
			var gname := str(entry.get("group", ""))
			var is_owner: bool = _GROUP_OWNER_ROLES.has(str(entry.get("role", "")))
			if not groups.has(gname):
				groups[gname] = {
					"group": gname,
					"scopeId": skey if (is_owner and skey != null) else chain_scope_id,
					"ownerStep": step.get("temp") if is_owner else null,
					"ownerOp": op_name if is_owner else null,
					"ownerIdentity": ident if is_owner else null,
					"ownerKey": skey if is_owner else null,
				}
			elif is_owner and groups[gname]["ownerStep"] == null:
				if skey != null:
					groups[gname]["scopeId"] = skey
				groups[gname]["ownerStep"] = step.get("temp")
				groups[gname]["ownerOp"] = op_name
				groups[gname]["ownerIdentity"] = ident
				groups[gname]["ownerKey"] = skey
	return groups

func _private_global_scope(tex_name: String) -> String:
	if _cur_state_key != null:
		return str(_cur_state_key)
	var owner = _claimed_private_globals.get(tex_name)
	if owner == null:
		_claimed_private_globals[tex_name] = _cur_node_id
		return _chain_scope_id
	if owner == _cur_node_id:
		return _chain_scope_id
	return "%s_%s" % [_chain_scope_id, _cur_node_id]

func _is_particle_tex(tex_name: String) -> bool:
	if _legacy_1x:
		return _particle_tex_re.search(tex_name) != null
	var decl = _find_cooperating_group_resource(_cur_effect_def, tex_name, _cur_op_name)
	return decl is Dictionary and decl.get("group") == "particles"

func _scope_particle_tex(tex_name: String) -> String:
	if _cur_particle_pipeline_id == null:
		return tex_name
	if _is_particle_tex(tex_name):
		return "%s_%s" % [tex_name, _cur_particle_pipeline_id]
	return tex_name

# Particle scoping takes priority over cooperating groups, private state, and shared chain state.
func _scope_chain_tex(tex_name: String) -> String:
	if not tex_name.begins_with("global_"):
		return tex_name
	if _legacy_1x:
		var particle_result := _scope_particle_tex(tex_name)
		if particle_result != tex_name:
			return particle_result
		return "%s_%s" % [tex_name, _global_scope(tex_name)]
	var decl = _find_cooperating_group_resource(_cur_effect_def, tex_name, _cur_op_name)
	if decl is Dictionary:
		if decl.get("group") == "particles":
			var pscope: String = str(_cur_particle_pipeline_id) if _cur_particle_pipeline_id != null else _private_global_scope(tex_name)
			var ptex := "%s_%s" % [tex_name, pscope]
			var is_owner: bool = str(decl.get("role", "")) == "owner" or _cur_creates_particles or _cur_particle_pipeline_id == null
			_record_state(tex_name, ptex, is_owner)
			if not is_owner and _cur_particle_owner is Dictionary:
				_record_shared_binding(tex_name, decl, _cur_particle_owner, ptex)
			return ptex
		var ginfo = _chain_cooperating_groups.get(str(decl.get("group", "")))
		var gscope: String = str(ginfo["scopeId"]) if (ginfo is Dictionary and ginfo.get("scopeId") != null) else _chain_scope_id
		var gtex := "%s_%s" % [tex_name, gscope]
		var is_gowner: bool = _GROUP_OWNER_ROLES.has(str(decl.get("role", "")))
		_record_state(tex_name, gtex, is_gowner)
		if not is_gowner:
			_record_shared_binding(tex_name, decl, ginfo if ginfo is Dictionary else {}, gtex)
		return gtex
	var private_tex := "%s_%s" % [tex_name, _private_global_scope(tex_name)]
	_record_state(tex_name, private_tex, true)
	return private_tex

# Mirror of expander.js recordState: an element's own state names (own), and the names keyed by
# its `_id:` state key.
func _record_state(state_name: String, keyed: String, own: bool) -> void:
	if not (_cur_step_record is Dictionary):
		return
	if own:
		_cur_step_record["state"][state_name] = keyed
	if _cur_element_state is Dictionary and _cur_state_key != null and keyed.contains(str(_cur_state_key)):
		_cur_element_state[state_name] = keyed

# Mirror of expander.js recordSharedBinding: the first reference of this step to a cooperating
# group's shared resource, with the group's owner.
func _record_shared_binding(tex_name: String, decl: Dictionary, owner_info: Dictionary, virtual_tex_id: String) -> void:
	if not (_cur_step_record is Dictionary):
		return
	if not _cur_step_record.has("shared"):
		_cur_step_record["shared"] = {}
	if _cur_step_record["shared"].has(tex_name):
		return
	var entry := {
		"step": _cur_step_temp,
		"op": _cur_op_name,
		"identity": _cur_identity,
		"group": decl.get("group"),
		"role": decl.get("role"),
		"resource": tex_name,
		"resourceRole": decl.get("resourceRole"),
		"ownerStep": owner_info.get("ownerStep"),
		"ownerOp": owner_info.get("ownerOp"),
		"ownerIdentity": owner_info.get("ownerIdentity"),
		"ownerKey": owner_info.get("ownerKey"),
		"key": virtual_tex_id,
	}
	_cur_step_record["shared"][tex_name] = entry
	_cooperating_bindings.append(entry)

# Find globals deliberately shared by different effects in a chain (reference
# expander.js collectGlobalTextureUsers): for each global_ texture a chain's effect
# defs reference, the set of distinct effect defs that name it.
func _collect_global_texture_users(chain: Array) -> Dictionary:
	var users := {}
	var effects := {}
	for step in chain:
		if not (step is Dictionary):
			continue
		if step.get("builtin") == true:
			continue
		var step_args = step.get("args")
		if step_args is Dictionary and step_args.get("_skip") == true:
			continue
		var effect = reg.get_effect(step.get("op"))
		if effect != null:
			effects[effect] = true
	for effect in effects.keys():
		var refs: Array = []
		if effect.get("textures") is Dictionary:
			refs.append_array(effect["textures"].keys())
		if effect.get("textures3d") is Dictionary:
			refs.append_array(effect["textures3d"].keys())
		if effect.get("globals") is Dictionary:
			for spec in effect["globals"].values():
				refs.append(spec.get("default") if spec is Dictionary else null)
		for key in ["outputTex", "outputTex3d", "outputGeo", "outputXyz", "outputVel", "outputRgba"]:
			refs.append(effect.get(key))
		for pass_ref in effect.get("passes", []):
			if pass_ref is Dictionary:
				if pass_ref.get("inputs") is Dictionary:
					refs.append_array(pass_ref["inputs"].values())
				if pass_ref.get("outputs") is Dictionary:
					refs.append_array(pass_ref["outputs"].values())
		for ref in refs:
			if not (ref is String) or not ref.begins_with("global_"):
				continue
			if not users.has(ref):
				users[ref] = {}
			users[ref][effect] = true
	return users

# A global_ texture is this instance's private state when this effect owns it and it
# is the only effect in the chain naming it (reference expander.js isPrivateGlobal).
# Read-only globals can be external uploads, whose bindings retain chain IDs.
func _is_private_global(tex_name: String) -> bool:
	if not _legacy_1x:
		return _find_cooperating_group_resource(_cur_effect_def, tex_name, _cur_op_name) == null
	var users = _global_texture_users.get(tex_name)
	return _owned_textures.has(tex_name) and users is Dictionary and users.size() == 1

func _global_scope(tex_name: String) -> String:
	return _instance_scope_id if _is_private_global(tex_name) else _chain_scope_id

# The first node to size private state from a param keeps the legacy chain-scoped
# name; any other node, of the same or another effect, gets its own
# (reference expander.js claimSizeParam).
func _claim_size_param(scoped_param: String, is_private: bool) -> String:
	var owner = _size_param_owners.get(scoped_param)
	if owner == null:
		_size_param_owners[scoped_param] = _cur_node_id
	if is_private and owner != null and owner != _cur_node_id:
		return "%s_%s" % [scoped_param, _cur_node_id]
	return scoped_param

func _is_surface_arg(arg) -> bool:
	if not (arg is Dictionary):
		return false
	var k = arg.get("kind")
	return k == "temp" or k == "output" or k == "source" or k == "feedback" or k == "vol" or k == "geo" or k == "xyz" or k == "vel" or k == "rgba" or k == "pipeline"

func _dim_references_param(dim) -> bool:
	return dim is Dictionary and (dim.has("param") or dim.has("screenDivide"))

# Format a value for a program-name suffix the way JS String() does: integer-valued floats lose the
# decimal (3.0 -> "3"), so the GDScript-float define values match the reference's program names.
func _js_num(v) -> String:
	if v is float and is_finite(v) and v == floor(v):
		return str(int(v))
	return str(v)

# ---------------------------------------------------------------- main

func expand(compilation_result: Dictionary, options: Dictionary = {}) -> Dictionary:
	var shader_overrides: Dictionary = options.get("shaderOverrides", {})
	_legacy_1x = ShadersPragma.is_legacy_1x_edition(compilation_result)
	_passes = []
	_errors = []
	_programs = {}
	_texture_specs = {}
	_texture_map = {}
	_media_steps = []
	_media_step_ids = {}
	_written_volumes = {}
	_read_volumes = {}
	_exported_textures = {}
	_last_written_surface = null
	_enums_std = reg.enums.std()
	_element_keys = {}
	_step_state_keys = {}
	_cooperating_bindings = []
	_cur_step_record = null
	_cur_element_state = null
	_cur_identity = null
	_cur_step_temp = null

	var plans: Array = compilation_result.get("plans", [])
	for plan_index in range(plans.size()):
		var plan = plans[plan_index]
		# Branch, Break, Continue and Return plans have no chain. The parser
		# and validator accept them, but the runtime does not execute them.
		if not (plan.get("chain") is Array):
			var keywords := {"Branch": "if", "Break": "break", "Continue": "continue", "Return": "return"}
			var keyword: String = keywords.get(str(plan.get("type")), str(plan.get("type")))
			_errors.push_back({"message": "The runtime does not yet execute control flow ('%s')" % keyword})
			continue
		var current_input = null
		var current_input3d = null
		var current_input_geo = null
		var current_input_xyz = null
		var current_input_vel = null
		var current_input_rgba = null
		var last_inline_write_target = null
		_cur_particle_pipeline_id = null
		_cur_particle_owner = null
		_cur_particle_height_tex = null
		_cur_particle_diffuse_tex = null
		_cur_particle_field_active = 0
		_cur_particle_diffuse_active = 0
		var pipeline_uniforms := {}
		_chain_scope_id = "chain_%d" % plan_index
		var volume_size_param := "volumeSize_%s" % _chain_scope_id
		_global_texture_users = _collect_global_texture_users(plan.get("chain", []))
		_chain_cooperating_groups = _collect_chain_cooperating_groups(plan.get("chain", []), _chain_scope_id)
		_seen_effects = {}
		_size_param_owners = {}
		_claimed_private_globals = {}

		for step in plan.get("chain", []):
			var step_args = step.get("args", {})
			var is_builtin = step.get("builtin") == true
			var op = step.get("op")

			if is_builtin and op == "_read":
				var tex = step_args.get("tex")
				if tex is Dictionary and tex.get("kind") == "output":
					current_input = "global_" + tex["name"]
				var node_id := "node_%s" % step["temp"]
				_texture_map[node_id + "_out"] = current_input
				continue
			if is_builtin and op == "_read3d":
				var tex3d = step_args.get("tex3d")
				var geo = step_args.get("geo")
				if tex3d != null:
					if tex3d.get("kind") == "vol" or tex3d.get("type") == "VolRef":
						current_input3d = "global_" + tex3d["name"]
					else:
						current_input3d = tex3d.get("name") if tex3d.get("name") else tex3d
				if geo != null:
					if geo.get("kind") == "geo" or geo.get("type") == "GeoRef":
						current_input_geo = "global_" + geo["name"]
					else:
						current_input_geo = geo.get("name") if geo.get("name") else geo
				# Resolve the producer scope after all plans have been expanded:
				# readers may precede writers to consume the previous frame.
				var volume = _written_volumes.get(current_input3d)
				if current_input3d != null and str(current_input3d) != "":
					# Preserve the writer visible at this read. A later filter
					# may rewrite the same surface without becoming its size owner.
					_read_volumes[volume_size_param] = {"surface": current_input3d, "writer": volume}
					pipeline_uniforms["volumeSize"] = volume["value"] if volume != null else 64
					pipeline_uniforms[volume_size_param] = pipeline_uniforms["volumeSize"]
				var node_id := "node_%s" % step["temp"]
				if current_input3d != null:
					_texture_map[node_id + "_out3d"] = current_input3d
				if current_input_geo != null:
					_texture_map[node_id + "_outGeo"] = current_input_geo
				continue
			if is_builtin and op == "_write":
				var tex = step_args.get("tex")
				if tex is Dictionary and current_input != null:
					if tex.get("name") != "none":
						var target_surface = "global_" + tex["name"]
						if current_input != target_surface:
							var node_id := "node_%s" % step["temp"]
							_passes.push_back({
								"id": node_id + "_write_blit", "program": "blit", "type": "render",
								"inputs": {"src": current_input}, "outputs": {"color": target_surface},
								"uniforms": {}, "nodeId": node_id, "stepIndex": step["temp"],
							})
							_ensure_blit_program()
							_last_written_surface = tex["name"]
							last_inline_write_target = {"kind": tex.get("kind"), "name": tex["name"]}
					var node_id2 := "node_%s" % step["temp"]
					_texture_map[node_id2 + "_out"] = current_input
				continue
			if is_builtin and op == "_write3d":
				var tex3d = step_args.get("tex3d")
				var geo = step_args.get("geo")
				var node_id := "node_%s" % step["temp"]
				if tex3d is Dictionary and tex3d.get("name") != "none" and current_input3d != null:
					var target_vol = "global_" + tex3d["name"]
					_exported_textures[target_vol] = current_input3d
					if _texture_specs.has(current_input3d):
						_texture_specs[target_vol] = _texture_specs[current_input3d].duplicate()
					if pipeline_uniforms.get("volumeSize") != null:
						_written_volumes[target_vol] = {"param": volume_size_param, "value": pipeline_uniforms["volumeSize"]}
					if current_input3d != target_vol:
						_passes.push_back({
							"id": node_id + "_write3d_vol_blit", "program": "blit", "type": "render",
							"inputs": {"src": current_input3d}, "outputs": {"color": target_vol},
							"uniforms": {}, "nodeId": node_id, "stepIndex": step["temp"],
						})
						_ensure_blit_program()
				if geo is Dictionary and geo.get("name") != "none" and current_input_geo != null:
					var target_geo = "global_" + geo["name"]
					_exported_textures[target_geo] = current_input_geo
					if _texture_specs.has(current_input_geo):
						_texture_specs[target_geo] = _texture_specs[current_input_geo].duplicate()
					if current_input_geo != target_geo:
						_passes.push_back({
							"id": node_id + "_write3d_geo_blit", "program": "blit", "type": "render",
							"inputs": {"src": current_input_geo}, "outputs": {"color": target_geo},
							"uniforms": {}, "nodeId": node_id, "stepIndex": step["temp"],
						})
				_texture_map[node_id + "_out"] = current_input
				_texture_map[node_id + "_out3d"] = current_input3d
				_texture_map[node_id + "_outGeo"] = current_input_geo
				continue
			if is_builtin and op == "_subchain_begin":
				_register_passthrough("node_%s" % step["temp"], current_input, current_input3d, current_input_geo, current_input_xyz, current_input_vel, current_input_rgba)
				continue
			if is_builtin and op == "_subchain_end":
				_register_passthrough("node_%s" % step["temp"], current_input, current_input3d, current_input_geo, current_input_xyz, current_input_vel, current_input_rgba)
				continue

			last_inline_write_target = null

			if step_args is Dictionary and step_args.get("_skip") == true:
				_register_passthrough("node_%s" % step["temp"], current_input, current_input3d, current_input_geo, current_input_xyz, current_input_vel, current_input_rgba)
				continue

			var effect_name = op
			var effect_def = reg.get_effect(effect_name)
			if effect_def == null:
				_errors.push_back({"message": "Effect '%s' not found" % effect_name, "step": step})
				continue

			var node_id := "node_%s" % step["temp"]
			_cur_node_id = node_id
			_cur_effect_def = effect_def
			_cur_op_name = str(effect_name)
			var ident = element_identity(step)
			_cur_state_key = element_state_key(ident, str(effect_name)) if ident != null else null
			_cur_state_id = str(_cur_state_key) if _cur_state_key != null else node_id
			_cur_identity = ident
			_cur_step_temp = step["temp"]
			_cur_element_state = null
			if _cur_state_key != null:
				_element_keys[ident] = {"op": str(effect_name), "key": str(_cur_state_key), "state": {}}
				_cur_element_state = _element_keys[ident]["state"]
			# Each element's own state names, keyed or by position, for a host that moves an
			# element's state as it names it (reference expander.js stateKeysOf()).
			_cur_step_record = {"op": str(effect_name), "state": {}}
			_step_state_keys[str(step["temp"])] = _cur_step_record
			# Preserve legacy IDs for the first instance. Repeated private state gets a
			# node suffix; cooperating effects retain the shared chain scope
			# (reference expander.js instanceScopeId).
			var repeated: bool = _seen_effects.has(effect_def)
			_seen_effects[effect_def] = true
			if _cur_state_key != null:
				_instance_scope_id = str(_cur_state_key)
			else:
				_instance_scope_id = "%s_%s" % [_chain_scope_id, node_id] if repeated else _chain_scope_id
			# Textures this effect writes; read-only globals are external uploads and
			# keep chain-scoped bindings.
			var owned := {}
			if effect_def.get("textures") is Dictionary:
				for k in effect_def["textures"]:
					owned[k] = true
			if effect_def.get("textures3d") is Dictionary:
				for k in effect_def["textures3d"]:
					owned[k] = true
			for pass_ref in effect_def.get("passes", []):
				if pass_ref is Dictionary and pass_ref.get("outputs") is Dictionary:
					for ov in pass_ref["outputs"].values():
						owned[ov] = true
			_owned_textures = owned
			var scoped_param_map := {}
			var globals = effect_def.get("globals", {})
			var textures = effect_def.get("textures")

			# Resolve upstream input BEFORE inline starter / particle surface resolution.
			if step.get("from") != null:
				var prev_node_id := "node_%s" % step["from"]
				current_input = _texture_map.get(prev_node_id + "_out")

			# Inline starter automatic binding of first unset input of each matching kind (Item 5).
			var is_inline_starter: bool = step.get("inlineStarter") == true and not _legacy_1x
			_cur_inline_bound_inputs = {}
			if is_inline_starter and globals is Dictionary:
				var authored_set := {}
				var authored_list = step.get("authoredInputs")
				if authored_list is Array:
					for aname in authored_list:
						authored_set[aname] = true
				var bound_surface := false
				var bound_volume := false
				var bound_geometry := false
				for gname in globals:
					var gdef = globals[gname]
					if not (gdef is Dictionary) or authored_set.has(gname):
						continue
					var gtype := str(gdef.get("type", ""))
					if gtype == "surface" and not bound_surface and current_input != null:
						_cur_inline_bound_inputs[gname] = current_input
						bound_surface = true
					elif gtype == "volume" and not bound_volume and current_input3d != null:
						_cur_inline_bound_inputs[gname] = current_input3d
						bound_volume = true
					elif gtype == "geometry" and not bound_geometry and current_input_geo != null:
						_cur_inline_bound_inputs[gname] = current_input_geo
						bound_geometry = true

			# Per-step volumeSize scope (inline starters isolate their own volumeSize).
			_cur_owns_volume_size = (globals is Dictionary and globals.has("volumeSize")) and (current_input3d == null or is_inline_starter)
			if is_inline_starter and _cur_owns_volume_size:
				_cur_step_volume_size_param = ("volumeSize_%s" % _cur_state_key) if _cur_state_key != null else _claim_size_param(volume_size_param, true)
			elif _cur_state_key != null and _cur_owns_volume_size:
				_cur_step_volume_size_param = "volumeSize_%s" % _cur_state_key
			else:
				_cur_step_volume_size_param = volume_size_param

			var creates_particle_textures: bool = textures is Dictionary and textures.has("global_xyz")
			_cur_creates_particles = creates_particle_textures
			if creates_particle_textures:
				_cur_particle_pipeline_id = _cur_state_id
				_cur_particle_owner = {
					"ownerStep": step.get("temp"),
					"ownerOp": str(effect_name),
					"ownerIdentity": ident,
					"ownerKey": _cur_state_key,
				}
				current_input_xyz = null
				current_input_vel = null
				current_input_rgba = null
				_cur_particle_height_tex = null
				_cur_particle_diffuse_tex = null
				_cur_particle_field_active = 0
				_cur_particle_diffuse_active = 0
				pipeline_uniforms.erase("fieldActive")
				pipeline_uniforms.erase("diffuseActive")
				if not _legacy_1x:
					var h_res = _cur_inline_bound_inputs.get("heightTex")
					if h_res == null and step_args is Dictionary and step_args.has("heightTex"):
						h_res = _resolve_surface_arg_value(step_args["heightTex"], current_input)
					if h_res != null:
						_cur_particle_height_tex = h_res
						_cur_particle_field_active = 1
					var d_res = _cur_inline_bound_inputs.get("diffuseTex")
					if d_res == null and step_args is Dictionary and step_args.has("diffuseTex"):
						d_res = _resolve_surface_arg_value(step_args["diffuseTex"], current_input)
					if d_res != null:
						_cur_particle_diffuse_tex = d_res
						_cur_particle_diffuse_active = 1

			# compile-time defines
			var compile_time_defines := {}
			if globals is Dictionary:
				var sorted_names = globals.keys()
				sorted_names.sort()
				for gname in sorted_names:
					var gdef = globals[gname]
					if not (gdef is Dictionary) or not gdef.get("define"):
						continue
					var value = gdef.get("default")
					if step_args is Dictionary and step_args.has(gname):
						var arg_val = step_args[gname]
						value = arg_val["value"] if (arg_val is Dictionary and arg_val.has("value")) else arg_val
					if gdef.get("type") == "member" and value is String:
						var resolved = _resolve_enum(value)
						if resolved != null:
							value = resolved
					if value != null:
						compile_time_defines[gdef["define"]] = value
			var program_define_suffix := ""
			for k in compile_time_defines:
				program_define_suffix += "__%s_%s" % [k, _js_num(compile_time_defines[k])]

			# program collection (skipped for JSON defs without shaders)
			var step_overrides = shader_overrides.get(step["temp"])
			var shaders_source = step_overrides if step_overrides != null else effect_def.get("shaders")
			if shaders_source is Dictionary:
				for prog_name in shaders_source:
					var unique_prog_name := "%s_%s%s" % [node_id, prog_name, program_define_suffix]
					if not _programs.has(unique_prog_name):
						var layouts = effect_def.get("uniformLayouts")
						var program_layout = layouts.get(prog_name) if (layouts is Dictionary and layouts.has(prog_name)) else effect_def.get("uniformLayout")
						var prog = shaders_source[prog_name].duplicate(true) if shaders_source[prog_name] is Dictionary else {}
						prog["uniformLayout"] = program_layout
						prog["defines"] = compile_time_defines.duplicate(true)
						_programs[unique_prog_name] = prog

			# texture specs
			if textures is Dictionary:
				for tex_name in textures:
					var spec = textures[tex_name]
					var virtual_tex_id
					var is_particle = _is_particle_tex(tex_name)
					var should_scope_particle = is_particle and _cur_particle_pipeline_id != null
					if tex_name.begins_with("global_"):
						virtual_tex_id = _scope_chain_tex(tex_name)
						if _legacy_1x:
							_record_state(tex_name, virtual_tex_id,
								_cur_creates_particles if should_scope_particle else _is_private_global(tex_name))
					else:
						# Node-local texture - add node prefix
						virtual_tex_id = "%s_%s" % [_cur_state_id, tex_name]
						_record_state(tex_name, virtual_tex_id, true)
					var should_scope_chain = tex_name.begins_with("global_") and not is_particle
					var has_param_ref = _dim_references_param(spec.get("width")) or _dim_references_param(spec.get("height"))
					var resolved_spec = spec.duplicate(true) if spec is Dictionary else spec
					var should_scope_params = should_scope_particle or should_scope_chain or (_cur_particle_pipeline_id != null and not tex_name.begins_with("global_")) or has_param_ref
					if should_scope_params:
						var scope_suffix = _cur_particle_pipeline_id if should_scope_particle else _chain_scope_id
						resolved_spec["width"] = _scope_dim_spec(spec.get("width"), scope_suffix, scoped_param_map, tex_name)
						resolved_spec["height"] = _scope_dim_spec(spec.get("height"), scope_suffix, scoped_param_map, tex_name)
					_texture_specs[virtual_tex_id] = resolved_spec

			var textures3d = effect_def.get("textures3d")
			if textures3d is Dictionary:
				for tex_name in textures3d:
					var spec = textures3d[tex_name]
					var virtual_tex_id
					if tex_name.begins_with("global_"):
						virtual_tex_id = _scope_chain_tex(tex_name)
						if _legacy_1x:
							_record_state(tex_name, virtual_tex_id, _is_private_global(tex_name))
					else:
						virtual_tex_id = "%s_%s" % [_cur_state_id, tex_name]
						_record_state(tex_name, virtual_tex_id, true)
					var s = spec.duplicate(true) if spec is Dictionary else {}
					s["is3D"] = true
					_texture_specs[virtual_tex_id] = s

			# Downstream particle effects inherit stateSize from the upstream emitter.
			var inherits_upstream_state_size: bool = (
				_cur_particle_pipeline_id != null
				and not _cur_creates_particles
				and pipeline_uniforms.get("stateSize") != null
			)
			# process globals -> pipeline_uniforms (defaults, not overwriting upstream)
			var color_mode_controlled := {}
			var step_color_mode_uniforms := {}
			if globals is Dictionary:
				for gname in globals:
					var gdef = globals[gname]
					if not (gdef is Dictionary):
						continue
					if gdef.get("uniform") and gdef.get("default") != null:
						var reset_own_vol: bool = (str(gdef["uniform"]) == "volumeSize" and is_inline_starter and _cur_owns_volume_size)
						# A particle emitter starting its own particle pipeline starts from its
						# own default instead of inheriting a stale upstream size.
						var reset_own_state: bool = str(gdef["uniform"]) == "stateSize" and _cur_creates_particles
						if reset_own_vol or reset_own_state or pipeline_uniforms.get(gdef["uniform"]) == null:
							var val = gdef["default"]
							if gdef.get("type") == "member" and val is String:
								var resolved = _resolve_enum(val)
								if resolved != null:
									val = resolved
							pipeline_uniforms[gdef["uniform"]] = val
					if gdef.get("type") == "surface" and gdef.get("colorModeUniform"):
						var cm_u := str(gdef["colorModeUniform"])
						# A forwarded particle flag stays per-step: it never enters the pipeline
						# uniforms (reference expander.js isParticleForwardedFlag).
						var is_pflag := _is_particle_forwarded_flag(gname, cm_u)
						if _cur_inline_bound_inputs.has(gname):
							step_color_mode_uniforms[cm_u] = 1
							if not is_pflag:
								pipeline_uniforms[cm_u] = 1
							color_mode_controlled[cm_u] = true
						elif _should_inherit_particle_surface(gname, step, step_args, globals):
							step_color_mode_uniforms[cm_u] = _cur_particle_field_active if cm_u == "fieldActive" else _cur_particle_diffuse_active
							color_mode_controlled[cm_u] = true
						elif not (step_args is Dictionary and step_args.has(gname)):
							var is_none = gdef.get("default") == "none"
							var active_val := 0 if is_none else 1
							step_color_mode_uniforms[cm_u] = active_val
							if not is_pflag:
								pipeline_uniforms[cm_u] = active_val

			# FIRST PASS: surface args populate colorModeControlledUniforms
			if step_args is Dictionary:
				for arg_name in step_args:
					if _cur_inline_bound_inputs.has(arg_name):
						continue
					var arg = step_args[arg_name]
					if _should_inherit_particle_surface(arg_name, step, step_args, globals):
						var g_inh = globals.get(arg_name) if globals is Dictionary else null
						if g_inh is Dictionary and g_inh.get("colorModeUniform"):
							color_mode_controlled[g_inh["colorModeUniform"]] = true
						continue
					if _is_surface_arg(arg):
						var global_def = globals.get(arg_name) if globals is Dictionary else null
						if global_def is Dictionary and global_def.get("colorModeUniform"):
							var cm_u := str(global_def["colorModeUniform"])
							var is_none = arg.get("name") == "none"
							var active_val := 0 if is_none else 1
							step_color_mode_uniforms[cm_u] = active_val
							if not _is_particle_forwarded_flag(arg_name, cm_u):
								pipeline_uniforms[cm_u] = active_val
							color_mode_controlled[cm_u] = true

			# SECOND PASS: non-surface args
			if step_args is Dictionary:
				for arg_name in step_args:
					if arg_name == "_id":
						continue
					var arg = step_args[arg_name]
					if arg_name == "_id" or arg_name == "_skip":
						continue
					if _is_surface_arg(arg):
						continue
					var uniform_name = arg_name
					if globals is Dictionary and globals.has(arg_name) and globals[arg_name] is Dictionary and globals[arg_name].get("uniform"):
						uniform_name = globals[arg_name]["uniform"]
					if color_mode_controlled.has(uniform_name):
						continue
					if uniform_name == "volumeSize" and current_input3d != null and not is_inline_starter and pipeline_uniforms.get("volumeSize") != null:
						continue
					# Downstream particle effects inherit stateSize from the upstream emitter
					# rather than overwriting it with a hidden default.
					if uniform_name == "stateSize" and inherits_upstream_state_size:
						continue
					var resolved_value
					if arg is Dictionary and arg.has("value"):
						resolved_value = arg["value"]
					else:
						resolved_value = arg
					pipeline_uniforms[uniform_name] = resolved_value

			# expand passes
			var effect_passes = effect_def.get("passes", [])
			var conditional_uniforms := {}
			for pass_def_scan in effect_passes:
				if not (pass_def_scan is Dictionary):
					continue
				var conditions_scan = pass_def_scan.get("conditions")
				if not (conditions_scan is Dictionary):
					continue
				for cond_list_key in ["runIf", "skipIf"]:
					var cond_list = conditions_scan.get(cond_list_key)
					if cond_list is Array:
						for condition in cond_list:
							if condition is Dictionary and condition.get("uniform") != null:
								conditional_uniforms[condition["uniform"]] = true
			for i in range(effect_passes.size()):
				var pass_def = effect_passes[i]
				var pass_id := "%s_pass_%d" % [node_id, i]
				var program_name := "%s_%s%s" % [node_id, pass_def.get("program"), program_define_suffix]
				var pass_defines = pass_def.get("defines") if pass_def is Dictionary else null
				if pass_defines is Dictionary and not pass_defines.is_empty():
					# Conditional passes select a per-variant program name without freezing an
					# animated selector into a global define (mirrors reference expander.js).
					# This port's `_programs` registry is never populated (no effect JSON
					# carries a `shaders` key), so there is no base entry to clone here.
					# orchestrator.gd's _defines_for_pass recovers the defines from this suffix.
					var define_keys = pass_defines.keys()
					define_keys.sort()
					var pass_define_suffix := ""
					for k in define_keys:
						pass_define_suffix += "__%s_%s" % [k, _js_num(pass_defines[k])]
					program_name += pass_define_suffix
				var pass_obj := {"id": pass_id, "program": program_name, "inputs": {}, "outputs": {}, "uniforms": {}}
				# Optional pass fields: include only when the passDef provides them (the reference's
				# object literal sets them to undefined otherwise, which JSON.stringify drops).
				for opt_key in ["entryPoint", "drawMode", "drawBuffers", "count", "countUniform", "repeat", "blend", "workgroups", "storageBuffers", "storageTextures", "conditions", "name", "type", "clear", "viewport", "samplerTypes"]:
					if pass_def is Dictionary and pass_def.has(opt_key) and pass_def[opt_key] != null:
						var val = pass_def[opt_key]
						pass_obj[opt_key] = val.duplicate(true) if (val is Dictionary or val is Array) else val
				pass_obj["effectKey"] = effect_name
				pass_obj["effectFunc"] = effect_def.get("func") if effect_def.get("func") else effect_name
				pass_obj["effectNamespace"] = effect_def.get("namespace")
				pass_obj["nodeId"] = node_id
				pass_obj["stepIndex"] = step["temp"]
				if _cur_state_key != null:
					pass_obj["stateId"] = str(_cur_state_key)
				if current_input3d != null and not is_inline_starter and pipeline_uniforms.get("volumeSize") != null:
					pass_obj["inheritsVolumeSize"] = true
				if inherits_upstream_state_size:
					pass_obj["inheritsStateSize"] = true

				pass_obj["uniforms"] = pipeline_uniforms.duplicate(true)
				for cm_k in step_color_mode_uniforms:
					pass_obj["uniforms"][cm_k] = step_color_mode_uniforms[cm_k]

				if globals is Dictionary:
					for gdef in globals.values():
						if gdef is Dictionary and gdef.get("uniform") and gdef.get("default") != null:
							if pass_obj["uniforms"].get(gdef["uniform"]) != null:
								continue
							var val = gdef["default"]
							if gdef.get("type") == "member" and val is String:
								var resolved = _resolve_enum(val)
								if resolved != null:
									val = resolved
							pass_obj["uniforms"][gdef["uniform"]] = val
							pipeline_uniforms[gdef["uniform"]] = val

				if globals is Dictionary:
					pass_obj["uniformSpecs"] = {}
					for arg_name in globals:
						var gdef = globals[arg_name]
						if not (gdef is Dictionary):
							continue
						var uniform_name = gdef.get("uniform") if gdef.get("uniform") else arg_name
						if (gdef.get("type") == "float" or gdef.get("type") == "int") and not gdef.get("choices"):
							pass_obj["uniformSpecs"][uniform_name] = {
								"type": gdef["type"],
								"min": gdef.get("min") if gdef.get("min") != null else 0,
								"max": gdef.get("max") if gdef.get("max") != null else 100,
							}
						elif gdef.get("type") == "int" and gdef.get("choices"):
							var is_conditional: bool = conditional_uniforms.get(uniform_name) == true
							if not _legacy_1x or is_conditional:
								# Integer selectors must resolve to whole numbers in every shader
								# pass and in CPU-side pass selection. Under 1.x editions, only
								# selectors read by pass conditions carry a uniformSpec, matching
								# 1.x behavior.
								var spec := {"type": "int"}
								if is_conditional:
									spec["legacyRound"] = true
								if _is_finite_number(gdef.get("min")) and _is_finite_number(gdef.get("max")):
									spec["min"] = gdef["min"]
									spec["max"] = gdef["max"]
								pass_obj["uniformSpecs"][uniform_name] = spec
						elif gdef.get("type") == "vec3":
							# A bound vec3 component selects within its own component's range:
							# a scalar bound applies to all three, an array gives one per
							# component.
							var range = _vec3_uniform_range(gdef)
							if range != null:
								pass_obj["uniformSpecs"][uniform_name] = range

				# map uniforms from step.args
				if step_args is Dictionary:
					for arg_name in step_args:
						if arg_name == "_id" or arg_name == "_skip":
							continue
						var arg = step_args[arg_name]
						if _is_surface_arg(arg):
							continue
						var uniform_name = arg_name
						if globals is Dictionary and globals.has(arg_name) and globals[arg_name] is Dictionary and globals[arg_name].get("uniform"):
							uniform_name = globals[arg_name]["uniform"]
						if globals is Dictionary:
							var is_controlled := false
							for gdef in globals.values():
								if gdef is Dictionary and gdef.get("colorModeUniform") == uniform_name:
									is_controlled = true
									break
							if is_controlled:
								continue
						if uniform_name == "volumeSize" and current_input3d != null and not is_inline_starter and pipeline_uniforms.get("volumeSize") != null:
							continue
						# Downstream particle effects inherit stateSize from the upstream
						# emitter rather than overwriting with local defaults.
						if uniform_name == "stateSize" and inherits_upstream_state_size:
							continue
						var resolved_value
						if arg is Dictionary and arg.has("value"):
							resolved_value = arg["value"]
						else:
							resolved_value = arg
						pass_obj["uniforms"][uniform_name] = resolved_value
						pipeline_uniforms[uniform_name] = resolved_value

				# pass-level uniforms from effect def
				var pdef_uniforms = pass_def.get("uniforms")
				if pdef_uniforms is Dictionary:
					for uniform_name in pdef_uniforms:
						var global_ref = pdef_uniforms[uniform_name]
						if global_ref is int or global_ref is float:
							pass_obj["uniforms"][uniform_name] = global_ref
							continue
						# globalRef is the name of the global parameter.
						# Record a renamed mapping so runtime parameter
						# updates reach this shader uniform too
						# (reference runtime/uniform-aliases.js; the port's
						# uniforms are baked at compile time and the field is
						# part of the expand/graph parity contract).
						if global_ref != uniform_name:
							if not (pass_obj.get("uniformAliases") is Dictionary):
								pass_obj["uniformAliases"] = {}
							pass_obj["uniformAliases"][uniform_name] = global_ref
							# A renamed vec3 uniform keeps its parameter's component ranges,
							# so its bound components scale as they do under the parameter's
							# own name.
							var alias_def = globals.get(global_ref) if globals is Dictionary else null
							if alias_def is Dictionary:
								var specs = pass_obj.get("uniformSpecs")
								var alias_key = alias_def.get("uniform") if alias_def.get("uniform") else global_ref
								if specs is Dictionary and specs.has(alias_key) \
										and (alias_def.get("type") == "vec3" or (alias_def.get("type") == "int" and not specs.has(uniform_name))):
									specs[uniform_name] = specs[alias_key]
						if step_color_mode_uniforms.has(uniform_name):
							pass_obj["uniforms"][uniform_name] = step_color_mode_uniforms[uniform_name]
						elif step_color_mode_uniforms.has(global_ref):
							pass_obj["uniforms"][uniform_name] = step_color_mode_uniforms[global_ref]
						elif pipeline_uniforms.get(uniform_name) != null:
							pass_obj["uniforms"][uniform_name] = pipeline_uniforms[uniform_name]
						elif pipeline_uniforms.get(global_ref) != null:
							pass_obj["uniforms"][uniform_name] = pipeline_uniforms[global_ref]
						elif globals is Dictionary and globals.has(global_ref):
							var global_def = globals[global_ref]
							if global_def is Dictionary and global_def.get("default") != null:
								var val = global_def["default"]
								if global_def.get("type") == "member" and val is String:
									var resolved = _resolve_enum(val)
									if resolved != null:
										val = resolved
								pass_obj["uniforms"][uniform_name] = val

				# palette expansion
				if globals is Dictionary:
					for arg_name in globals:
						var global_def = globals[arg_name]
						if not (global_def is Dictionary) or global_def.get("type") != "palette":
							continue
						var uniform_name = global_def.get("uniform") if global_def.get("uniform") else arg_name
						var index = pass_obj["uniforms"].get(uniform_name)
						if not (index is float or index is int):
							continue
						var expanded = PaletteExpansion.expand_palette(index)
						if expanded == null:
							continue
						for u_name in expanded:
							if pass_obj["uniforms"].has(u_name):
								var u_value = expanded[u_name]
								pass_obj["uniforms"][u_name] = u_value.duplicate() if u_value is Array else u_value
								pipeline_uniforms[u_name] = pass_obj["uniforms"][u_name]

				# map inputs
				var pdef_inputs = pass_def.get("inputs")
				if pdef_inputs is Dictionary:
					for uniform_name in pdef_inputs:
						_map_input(pass_obj, uniform_name, pdef_inputs[uniform_name], current_input, current_input3d, current_input_geo, current_input_xyz, current_input_vel, current_input_rgba, effect_def, step, step_args, node_id, plan)

				# map outputs
				var storage_targets = pass_def.get("storageTextures")
				if storage_targets is Dictionary:
					pass_obj["storageTextures"] = {}
					for binding in storage_targets:
						var tex_ref: String = storage_targets[binding]
						var virtual_tex: String
						if tex_ref == "outputTex":
							var step_index: int = plan["chain"].find(step)
							var next_step = plan["chain"][step_index + 1] if step_index + 1 < plan["chain"].size() else null
							var last_pass: bool = i == effect_passes.size() - 1
							var inline_write = next_step.get("args", {}).get("tex") if last_pass and next_step is Dictionary and next_step.get("builtin") and next_step.get("op") == "_write" else null
							if inline_write is Dictionary and inline_write.get("name") != "none":
								var prefix := "feedback" if inline_write.get("kind") == "feedback" else "global"
								virtual_tex = prefix + "_" + str(inline_write["name"])
								_last_written_surface = inline_write["name"]
							elif step_index == plan["chain"].size() - 1 and last_pass and plan.get("write") != null:
								var written = plan["write"]
								var name = written.get("name") if written is Dictionary else written
								var prefix := "feedback" if written is Dictionary and written.get("kind") == "feedback" else "global"
								virtual_tex = prefix + "_" + str(name)
								_last_written_surface = name
							else:
								virtual_tex = node_id + "_out"
							_texture_map[node_id + "_out"] = virtual_tex
						elif tex_ref.begins_with("global_"):
							virtual_tex = _scope_chain_tex(tex_ref)
						else:
							virtual_tex = node_id + "_" + tex_ref
							if _texture_specs.has(virtual_tex):
								var spec: Dictionary = _texture_specs[virtual_tex]
								var usage: Array = spec.get("usage", ["render", "sample", "copySrc", "copyDst"]).duplicate()
								if not usage.has("storage"):
									usage.append("storage")
								spec["usage"] = usage
						pass_obj["storageTextures"][binding] = virtual_tex
					if not (pass_def.get("outputs") is Dictionary):
						pass_obj.erase("outputs")

				var pdef_outputs = pass_def.get("outputs")
				if pdef_outputs is Dictionary:
					var is_last_step = step == plan["chain"][plan["chain"].size() - 1]
					var is_last_pass = i == effect_passes.size() - 1
					for attachment in pdef_outputs:
						_map_output(pass_obj, attachment, pdef_outputs[attachment], current_input3d, current_input_geo, current_input_xyz, current_input_vel, current_input_rgba, node_id, plan, is_last_step, is_last_pass)
						# _map_output may update _last_written_surface

				# propagate scoped param uniforms
				for original_param in scoped_param_map:
					var scoped_param = scoped_param_map[original_param]
					if pass_obj["uniforms"].get(original_param) != null:
						pass_obj["uniforms"][scoped_param] = pass_obj["uniforms"][original_param]
						pipeline_uniforms[scoped_param] = pass_obj["uniforms"][original_param]
				if scoped_param_map.size() > 0:
					pass_obj["scopedParams"] = scoped_param_map.duplicate(true)

				_passes.push_back(pass_obj)

			# update currentInput for next step
			current_input = _texture_map.get(node_id + "_out")

			# explicit outputTex passthrough
			if effect_def.get("outputTex") and current_input == null:
				var internal_tex_name = effect_def["outputTex"]
				if internal_tex_name == "inputTex":
					if step.get("from") != null:
						var prev_node_id := "node_%s" % step["from"]
						var prev_output = _texture_map.get(prev_node_id + "_out")
						if prev_output != null:
							_texture_map[node_id + "_out"] = prev_output
							current_input = prev_output
				else:
					var virtual_tex_id = _scope_chain_tex(internal_tex_name) if internal_tex_name.begins_with("global_") else "%s_%s" % [node_id, internal_tex_name]
					_texture_map[node_id + "_out"] = virtual_tex_id
					current_input = virtual_tex_id

			var out3d = _texture_map.get(node_id + "_out3d")
			if out3d != null:
				current_input3d = out3d
			var out_xyz = _texture_map.get(node_id + "_outXyz")
			if out_xyz != null:
				current_input_xyz = out_xyz
			var out_vel = _texture_map.get(node_id + "_outVel")
			if out_vel != null:
				current_input_vel = out_vel
			var out_rgba = _texture_map.get(node_id + "_outRgba")
			if out_rgba != null:
				current_input_rgba = out_rgba

			# explicit outputTex3d
			if effect_def.get("outputTex3d") and out3d == null:
				var internal_tex_name = effect_def["outputTex3d"]
				if internal_tex_name == "inputTex3d":
					if current_input3d != null:
						_texture_map[node_id + "_out3d"] = current_input3d
				else:
					var virtual_tex_id = _scope_chain_tex(internal_tex_name) if internal_tex_name.begins_with("global_") else "%s_%s" % [node_id, internal_tex_name]
					_texture_map[node_id + "_out3d"] = virtual_tex_id
					current_input3d = virtual_tex_id

			if effect_def.get("outputGeo"):
				var geo_tex_name = effect_def["outputGeo"]
				if geo_tex_name == "inputGeo":
					if current_input_geo != null:
						_texture_map[node_id + "_outGeo"] = current_input_geo
				else:
					var virtual_geo_id := "%s_%s" % [node_id, geo_tex_name]
					_texture_map[node_id + "_outGeo"] = virtual_geo_id
					current_input_geo = virtual_geo_id

			if effect_def.get("outputXyz") and out_xyz == null:
				current_input_xyz = _output_state_tex(effect_def["outputXyz"], "inputXyz", current_input_xyz, node_id, "_outXyz")
			if effect_def.get("outputVel") and out_vel == null:
				current_input_vel = _output_state_tex(effect_def["outputVel"], "inputVel", current_input_vel, node_id, "_outVel")
			if effect_def.get("outputRgba") and out_rgba == null:
				current_input_rgba = _output_state_tex(effect_def["outputRgba"], "inputRgba", current_input_rgba, node_id, "_outRgba")

		# final chain output (.write)
		if plan.get("write") != null and current_input != null:
			var pw = plan["write"]
			var out_name = pw["name"] if pw is Dictionary else pw
			_last_written_surface = out_name
			var already_written = last_inline_write_target != null and last_inline_write_target.get("kind") == "output" and last_inline_write_target.get("name") == out_name
			if not already_written:
				var target_surface = "global_" + out_name
				if current_input != target_surface:
					_passes.push_back({
						"id": "final_blit_" + out_name, "program": "blit", "type": "render",
						"inputs": {"src": current_input}, "outputs": {"color": target_surface}, "uniforms": {},
					})

	_resolve_volume_handoffs()

	var render_surface
	if compilation_result.get("render") != null:
		render_surface = compilation_result["render"]
	elif _last_written_surface != null:
		render_surface = _last_written_surface
	else:
		_errors.push_back({"message": "No render surface specified and no write() found - add render(oN) or write(oN)"})
		render_surface = null

	var out := {"passes": _passes, "errors": _errors, "programs": _programs, "textureSpecs": _texture_specs, "renderSurface": render_surface, "mediaSteps": _media_steps}
	out["elementKeys"] = _element_keys
	out["stepStateKeys"] = _step_state_keys
	out["cooperatingBindings"] = _cooperating_bindings
	return out

# Follow volume handoffs after expansion so ordering and re-export do not change atlas
# dimensions (reference expander). Cycles without a producer retain their defaults.
func _resolve_volume_handoffs() -> void:
	var resolved := {}
	for param in _read_volumes.keys():
		var source = _resolve_volume(param, {})
		if source != null:
			resolved[param] = source
	for id in _exported_textures.keys():
		_resolve_export(id, {})
	for spec in _texture_specs.values():
		if not (spec is Dictionary):
			continue
		for axis in ["width", "height", "depth"]:
			var dim = spec.get(axis)
			if dim is Dictionary and resolved.has(dim.get("param")):
				var scoped: Dictionary = dim.duplicate()
				scoped["param"] = resolved[dim["param"]]["param"]
				spec[axis] = scoped
	for pass_obj in _passes:
		var uniforms = pass_obj.get("uniforms")
		if not (uniforms is Dictionary):
			continue
		for param in resolved:
			if not uniforms.has(param):
				continue
			var source: Dictionary = resolved[param]
			uniforms.erase(param)
			uniforms[source["param"]] = source["value"]
			uniforms["volumeSize"] = source["value"]
			var scoped_params = pass_obj.get("scopedParams")
			if scoped_params is Dictionary and scoped_params.get("volumeSize") == param:
				scoped_params["volumeSize"] = source["param"]

func _resolve_volume(param, visited: Dictionary):
	if visited.has(param):
		return null
	visited[param] = true
	var read = _read_volumes.get(param)
	var writer = null
	if read != null:
		writer = read.get("writer")
		if writer == null:
			writer = _written_volumes.get(read.get("surface"))
	if writer == null or writer["param"] == param:
		return null
	var deeper = _resolve_volume(writer["param"], visited)
	return deeper if deeper != null else writer

func _resolve_export(id, visited: Dictionary):
	if visited.has(id):
		return _texture_specs.get(id)
	visited[id] = true
	var source = _exported_textures.get(id)
	if source == null or source == id:
		return _texture_specs.get(id)
	var spec = _resolve_export(source, visited)
	if spec != null:
		_texture_specs[id] = spec.duplicate()
	return _texture_specs.get(id)

# Scope a dimension spec's param reference to this pipeline/chain (tracks the mapping).
func _scope_dim_spec(dim_spec, scope_suffix: String, scoped_param_map: Dictionary, tex_name: String = ""):
	if dim_spec is Dictionary and dim_spec.has("param"):
		var original_param = dim_spec["param"]
		var is_private_tex: bool = not tex_name.begins_with("global_") or _is_private_global(tex_name)
		var is_particle_scoped: bool = _is_particle_tex(tex_name) and _cur_particle_pipeline_id != null
		# Downstream particle effects always inherit stateSize from the upstream emitter while
		# keeping private textures (e.g. global_flow_base_color, global_life_data,
		# global_zState, depthOrderA/B) under their own texture ownership.
		var inherits_emitter_state_size: bool = (
			original_param == "stateSize"
			and _cur_particle_pipeline_id != null
			and not _cur_creates_particles
		)
		var scoped_param: String
		if original_param == "volumeSize":
			scoped_param = _cur_step_volume_size_param if not _cur_step_volume_size_param.is_empty() else ("volumeSize_%s" % _chain_scope_id)
		elif inherits_emitter_state_size:
			scoped_param = "%s_%s" % [original_param, _cur_particle_pipeline_id]
		elif _cur_state_key != null and is_private_tex and not is_particle_scoped:
			scoped_param = "%s_%s" % [original_param, _cur_state_key]
		else:
			scoped_param = _chain_size_param("%s_%s" % [original_param, scope_suffix], tex_name)
		var particle_scoped: bool = is_particle_scoped or inherits_emitter_state_size
		var owns_this_param: bool
		if original_param == "volumeSize":
			owns_this_param = _cur_owns_volume_size
		else:
			owns_this_param = _cur_creates_particles if particle_scoped else is_private_tex
		_record_state(str(original_param), scoped_param, owns_this_param)
		# Downstream particle effects always inherit stateSize from the emitter and never
		# write their own default over it, so they record no mapping.
		if not inherits_emitter_state_size:
			scoped_param_map[original_param] = scoped_param
		var d = dim_spec.duplicate(true)
		d["param"] = scoped_param
		return d
	if dim_spec is Dictionary and dim_spec.has("screenDivide"):
		var original_param = dim_spec["screenDivide"]
		var is_private_tex: bool = not tex_name.begins_with("global_") or _is_private_global(tex_name)
		var is_particle_scoped: bool = _is_particle_tex(tex_name) and _cur_particle_pipeline_id != null
		var scoped_param: String
		if _cur_state_key != null and is_private_tex and not is_particle_scoped:
			scoped_param = "%s_%s" % [original_param, _cur_state_key]
		else:
			scoped_param = _chain_size_param("%s_%s" % [original_param, scope_suffix], tex_name)
		_record_state(str(original_param), scoped_param, _cur_creates_particles if is_particle_scoped else is_private_tex)
		scoped_param_map[original_param] = scoped_param
		var d = dim_spec.duplicate(true)
		d["screenDivide"] = scoped_param
		return d
	return dim_spec

func _resolve_surface_arg_value(arg, current_input):
	if arg == null:
		return null
	if arg is Dictionary:
		var ak = arg.get("kind")
		var aname = arg.get("name")
		if ak == "temp":
			return _texture_map.get("node_%s_out" % arg.get("index"))
		if ak == "pipeline" and (aname == "inputTex" or aname == "inputColor"):
			return current_input if current_input != null else aname
		if ak == "output" or ak == "source" or ak == "vol" or ak == "geo" or ak == "xyz" or ak == "vel" or ak == "rgba":
			return null if aname == "none" else "global_" + str(aname)
		return null
	if arg is String:
		return null if arg == "none" else _resolve_global_surface_ref(arg)
	return null

func _is_particle_forwarded_flag(gname: String, uname: String) -> bool:
	return _cur_particle_pipeline_id != null and ((gname == "heightTex" and uname == "fieldActive") or (gname == "diffuseTex" and uname == "diffuseActive"))

func _is_explicit_surface_arg(param_name: String, step: Dictionary, step_args, globals) -> bool:
	if _cur_inline_bound_inputs.has(param_name):
		return true
	if not (step_args is Dictionary) or not step_args.has(param_name):
		return false
	var raw_kw = step.get("rawKwargs")
	if raw_kw is Dictionary and raw_kw.has(param_name):
		return true
	var aliases = _cur_effect_def.get("paramAliases")
	if raw_kw is Dictionary and aliases is Dictionary:
		for old_k in aliases:
			if aliases[old_k] == param_name and raw_kw.has(old_k):
				return true
	var gdef = globals.get(param_name) if globals is Dictionary else null
	var arg = step_args[param_name]
	var def_val = gdef.get("default") if gdef is Dictionary else null
	if def_val == "none":
		return not (arg == "none" or (arg is Dictionary and arg.get("name") == "none"))
	return true

func _should_inherit_particle_surface(param_name: String, step: Dictionary, step_args, globals) -> bool:
	if _legacy_1x or _cur_creates_particles or _cur_particle_pipeline_id == null:
		return false
	if param_name == "heightTex" and _cur_particle_height_tex != null:
		return not _is_explicit_surface_arg("heightTex", step, step_args, globals)
	if param_name == "diffuseTex" and _cur_particle_diffuse_tex != null:
		return not _is_explicit_surface_arg("diffuseTex", step, step_args, globals)
	return false

# Reference expander.js chainSizeParam: particle-scoped dimensions keep the plain
# chain-scoped name; other dimensions of private state get a node-scoped name once
# another node already claimed the chain-scoped one.
func _chain_size_param(scoped_param: String, tex_name: String) -> String:
	if _is_particle_tex(tex_name) and _cur_particle_pipeline_id != null:
		return scoped_param
	var is_private_tex: bool = not tex_name.begins_with("global_") or _is_private_global(tex_name)
	return _claim_size_param(scoped_param, is_private_tex)

func _output_state_tex(tex_name, input_name: String, current, node_id: String, out_key: String):
	if tex_name == input_name:
		if current != null:
			_texture_map[node_id + out_key] = current
		return current
	var virtual_id = _scope_chain_tex(tex_name) if tex_name.begins_with("global_") else "%s_%s" % [node_id, tex_name]
	_texture_map[node_id + out_key] = virtual_id
	return virtual_id

func _map_input(pass_obj: Dictionary, uniform_name, tex_ref, current_input, current_input3d, current_input_geo, current_input_xyz, current_input_vel, current_input_rgba, effect_def: Dictionary, step: Dictionary, step_args, node_id: String, plan: Dictionary) -> void:
	var is_pipeline_input = tex_ref == "inputTex" or (tex_ref is String and tex_ref.begins_with("o") and tex_ref.substr(1).is_valid_int())
	if is_pipeline_input:
		pass_obj["inputs"][uniform_name] = current_input if current_input != null else tex_ref
	elif tex_ref == "inputTex3d":
		pass_obj["inputs"][uniform_name] = current_input3d if current_input3d != null else tex_ref
	elif tex_ref == "inputGeo":
		pass_obj["inputs"][uniform_name] = current_input_geo if current_input_geo != null else tex_ref
	elif tex_ref == "inputXyz":
		pass_obj["inputs"][uniform_name] = current_input_xyz if current_input_xyz != null else tex_ref
	elif tex_ref == "inputVel":
		pass_obj["inputs"][uniform_name] = current_input_vel if current_input_vel != null else tex_ref
	elif tex_ref == "inputRgba":
		pass_obj["inputs"][uniform_name] = current_input_rgba if current_input_rgba != null else tex_ref
	elif tex_ref == "noise":
		pass_obj["inputs"][uniform_name] = "global_noise"
	elif tex_ref == "midiNoteGrid":
		pass_obj["inputs"][uniform_name] = "midiNoteGrid"
	elif tex_ref == "feedback" or tex_ref == "selfTex":
		if plan.get("write") != null:
			var pw = plan["write"]
			var out_name = pw["name"] if pw is Dictionary else pw
			var out_kind = pw.get("kind") if (pw is Dictionary and pw.get("kind")) else "output"
			var prefix = "feedback" if out_kind == "feedback" else "global"
			pass_obj["inputs"][uniform_name] = "%s_%s" % [prefix, out_name]
		else:
			pass_obj["inputs"][uniform_name] = current_input if current_input != null else "global_inputTex"
	elif effect_def.get("externalTexture") and tex_ref == effect_def.get("externalTexture"):
		# An element keyed by its `_id:` binds `<key>_<texRef>`, so a host's upload stays
		# bound when other elements are edited.
		var tex_id: String = ("%s_%s" % [_cur_state_key, tex_ref]) if _cur_state_key != null else ("%s_step_%s" % [tex_ref, step["temp"]])
		_record_state(str(tex_ref), tex_id, true)
		pass_obj["inputs"][uniform_name] = tex_id
		if not _media_step_ids.has(tex_id):
			_media_step_ids[tex_id] = true
			_media_steps.push_back({"textureId": tex_id, "uniform": uniform_name,
				"stepIndex": step["temp"], "effect": step.get("op")})
	elif _cur_inline_bound_inputs.has(tex_ref):
		pass_obj["inputs"][uniform_name] = _cur_inline_bound_inputs[tex_ref]
	elif tex_ref == "heightTex" and _should_inherit_particle_surface("heightTex", step, step_args, effect_def.get("globals")):
		pass_obj["inputs"][uniform_name] = _cur_particle_height_tex
	elif tex_ref == "diffuseTex" and _should_inherit_particle_surface("diffuseTex", step, step_args, effect_def.get("globals")):
		pass_obj["inputs"][uniform_name] = _cur_particle_diffuse_tex
	elif step_args is Dictionary and step_args.has(tex_ref):
		var arg = step_args[tex_ref]
		if arg == null:
			return
		var ak = arg.get("kind") if arg is Dictionary else null
		if ak == "temp":
			pass_obj["inputs"][uniform_name] = _texture_map.get("node_%s_out" % arg["index"])
		elif ak == "pipeline" and (arg.get("name") == "inputTex" or arg.get("name") == "inputColor"):
			pass_obj["inputs"][uniform_name] = current_input if current_input != null else arg.get("name")
		elif ak == "output" or ak == "source" or ak == "vol" or ak == "geo" or ak == "xyz" or ak == "vel" or ak == "rgba":
			pass_obj["inputs"][uniform_name] = "none" if arg.get("name") == "none" else "global_" + arg["name"]
		elif arg is String:
			pass_obj["inputs"][uniform_name] = _resolve_global_surface_ref(arg)
	elif _global_default(effect_def, tex_ref) != null:
		var default_val = _global_default(effect_def, tex_ref)
		if default_val == "none":
			pass_obj["inputs"][uniform_name] = "none"
		elif default_val == "inputTex" or default_val == "inputColor":
			pass_obj["inputs"][uniform_name] = current_input if current_input != null else default_val
		elif default_val is String and _surface_ref_re.search(default_val) != null:
			pass_obj["inputs"][uniform_name] = "global_" + default_val
		elif default_val is String and default_val.begins_with("global_"):
			pass_obj["inputs"][uniform_name] = _scope_chain_tex(default_val)
		else:
			pass_obj["inputs"][uniform_name] = default_val
	elif tex_ref is String and tex_ref.begins_with("global_"):
		pass_obj["inputs"][uniform_name] = _scope_chain_tex(tex_ref)
	elif tex_ref == "outputTex":
		pass_obj["inputs"][uniform_name] = node_id + "_out"
	else:
		pass_obj["inputs"][uniform_name] = "%s_%s" % [_cur_state_id, tex_ref]

func _global_default(effect_def: Dictionary, name):
	var globals = effect_def.get("globals")
	if globals is Dictionary and globals.has(name) and globals[name] is Dictionary and globals[name].get("default") != null:
		return globals[name]["default"]
	return null

func _map_output(pass_obj: Dictionary, attachment, tex_ref, current_input3d, current_input_geo, current_input_xyz, current_input_vel, current_input_rgba, node_id: String, plan: Dictionary, is_last_step: bool, is_last_pass: bool) -> void:
	var virtual_tex
	if tex_ref == "outputTex":
		if is_last_step and is_last_pass and plan.get("write") != null:
			var pw = plan["write"]
			var out_name = pw["name"] if pw is Dictionary else pw
			var out_kind = pw.get("kind") if (pw is Dictionary and pw.get("kind")) else "output"
			var prefix = "feedback" if out_kind == "feedback" else "global"
			virtual_tex = "%s_%s" % [prefix, out_name]
			_last_written_surface = out_name
		else:
			virtual_tex = node_id + "_out"
		_texture_map[virtual_tex] = virtual_tex
		_texture_map[node_id + "_out"] = virtual_tex
	elif tex_ref == "outputTex3d":
		virtual_tex = node_id + "_out3d"
		_texture_map[node_id + "_out3d"] = virtual_tex
	elif tex_ref == "outputXyz":
		virtual_tex = node_id + "_outXyz"
		_texture_map[node_id + "_outXyz"] = virtual_tex
	elif tex_ref == "outputVel":
		virtual_tex = node_id + "_outVel"
		_texture_map[node_id + "_outVel"] = virtual_tex
	elif tex_ref == "outputRgba":
		virtual_tex = node_id + "_outRgba"
		_texture_map[node_id + "_outRgba"] = virtual_tex
	elif tex_ref == "inputTex3d":
		virtual_tex = current_input3d if current_input3d != null else node_id + "_inputTex3d"
	elif tex_ref == "inputGeo":
		virtual_tex = current_input_geo if current_input_geo != null else node_id + "_inputGeo"
	elif tex_ref == "inputXyz":
		virtual_tex = current_input_xyz if current_input_xyz != null else node_id + "_inputXyz"
	elif tex_ref == "inputVel":
		virtual_tex = current_input_vel if current_input_vel != null else node_id + "_inputVel"
	elif tex_ref == "inputRgba":
		virtual_tex = current_input_rgba if current_input_rgba != null else node_id + "_inputRgba"
	elif tex_ref is String and tex_ref.begins_with("global_"):
		virtual_tex = _scope_chain_tex(tex_ref)
	elif tex_ref is String and tex_ref.begins_with("feedback_"):
		virtual_tex = tex_ref
	else:
		virtual_tex = "%s_%s" % [_cur_state_id, tex_ref]
	pass_obj["outputs"][attachment] = virtual_tex
