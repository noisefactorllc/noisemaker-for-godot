# resources.gd — liveness analysis + linear-scan texture pooling. Port of TD
# compiler/graph/resources.py (1:1 with hlsl Resources.cs / shaders/src/runtime/resources.js,
# reference/04 §1).
#
# allocate_resources(passes) maps virtual pooled texIds -> physical slots "phys_N" (the producer
# of RenderGraph.allocations). PARITY-CRITICAL (reference/04 §1.3): output allocation (insertion
# order of pass.outputs then pass.storageTextures values) happens BEFORE release of the
# textures whose liveness ends at the pass (resolved inputs, then outputs) within a pass;
# the free-slot search picks the FIRST freeList entry with availableAfter < i; only 'global_' ids
# are excluded (infinite-lived). Fully deterministic, no float math.
extends RefCounted

static func _touch(lifetime: Dictionary, tex_id, index: int) -> void:
	if not (tex_id is String) or tex_id == "":
		return
	# Ignore globals for liveness analysis (they are infinite).
	if (tex_id as String).begins_with("global_"):
		return
	if not lifetime.has(tex_id):
		lifetime[tex_id] = [index, index]
	else:
		var l: Array = lifetime[tex_id]
		if index < l[0]:
			l[0] = index
		if index > l[1]:
			l[1] = index

# Every texture id written by a pass: render outputs and compute storage texture targets
# (reference resources.js passOutputTextures).
static func _pass_output_textures(p) -> Array:
	var written: Array = []
	if not (p is Dictionary):
		return written
	for key in ["outputs", "storageTextures"]:
		var m = p.get(key)
		if m is Dictionary:
			for tex_id in m.values():
				if tex_id is String and tex_id != "":
					written.append(tex_id)
	return written

# The value flowing down the 2D chain into the pass at `index`: the main output of the most
# recent pass that belongs to a different node (reference findUpstreamChainTexture).
static func _find_upstream_chain_texture(passes: Array, index: int, node_id: String, node_output: RegEx):
	var own_output := node_id + "_out"
	for previous in range(index - 1, -1, -1):
		for tex_id in _pass_output_textures(passes[previous]):
			if tex_id == own_output:
				continue
			if node_output.search(tex_id) != null:
				return tex_id
	return null

static func _build_input_aliases(passes: Array) -> Dictionary:
	var aliases := {}
	var written := {}
	var node_output := RegEx.create_from_string("^node_\\d+_out$")
	for p in passes:
		for tex_id in _pass_output_textures(p):
			written[tex_id] = true
	for index in range(passes.size()):
		var p = passes[index]
		if not (p is Dictionary) or not (p.get("inputs") is Dictionary):
			continue
		var node_id = p.get("nodeId")
		if not (node_id is String) or node_id == "":
			continue
		var own_id = p.get("stateId") if p.get("stateId") != null else node_id
		if not (own_id is String) or own_id == "":
			continue
		for tex_id in p["inputs"].values():
			if not (tex_id is String) or written.has(tex_id) or aliases.has(tex_id):
				continue
			if tex_id != own_id + "_inputTex" and tex_id != own_id + "_inputColor":
				continue
			var upstream = _find_upstream_chain_texture(passes, index, node_id, node_output)
			if upstream != null:
				aliases[tex_id] = upstream
	return aliases

static func _analyze_liveness(passes: Array) -> Dictionary:
	var lifetime := {}  # texId -> [start, end]
	var aliases := _build_input_aliases(passes)
	for index in range(passes.size()):
		var p = passes[index]
		if not (p is Dictionary):
			continue
		# Inputs are read at this index, through the texture they actually name.
		var inputs = p.get("inputs")
		if inputs is Dictionary:
			for tex in inputs.values():
				_touch(lifetime, aliases.get(tex, tex), index)
		# Outputs (render targets and compute storage targets) are written at this index.
		for tex in _pass_output_textures(p):
			_touch(lifetime, tex, index)
	return lifetime

static func allocate_resources(passes: Array) -> Dictionary:
	var lifetime := _analyze_liveness(passes)
	var aliases := _build_input_aliases(passes)
	var allocations := {}     # texId -> "phys_N" (insertion-ordered)
	var free_list: Array = [] # list of [phys_id, available_after]
	var physical_count := 0

	for i in range(passes.size()):
		var p = passes[i]
		if not (p is Dictionary):
			continue
		# 1. allocate outputs (definitions)
		for tex_id in _pass_output_textures(p):
			if tex_id.begins_with("global_"):
				continue
			if allocations.has(tex_id):
				continue
			var free_idx := -1
			for k in range(free_list.size()):
				if free_list[k][1] < i:
					free_idx = k
					break
			if free_idx != -1:
				var phys_id = free_list[free_idx][0]
				free_list.remove_at(free_idx)
				allocations[tex_id] = phys_id
			else:
				allocations[tex_id] = "phys_%d" % physical_count
				physical_count += 1

		# 2. Release textures whose liveness ends at this pass (both resolved inputs and
		# outputs/storageTextures). A pass may touch one texture under several names
		# (lighting's inputTex and heightMap, or both input and output); release it at most
		# once so its slot is never handed to two textures that are live together.
		var touched := {}
		var inputs = p.get("inputs")
		if inputs is Dictionary:
			for input_id in inputs.values():
				var tex_id = aliases.get(input_id, input_id)
				if tex_id is String:
					touched[tex_id] = true
		for tex_id in _pass_output_textures(p):
			touched[tex_id] = true
		for tex_id in touched:
			if tex_id.begins_with("global_"):
				continue
			if lifetime.has(tex_id):
				var l: Array = lifetime[tex_id]
				if l[1] == i and allocations.has(tex_id):
					# It becomes available AFTER this pass is done.
					free_list.append([allocations[tex_id], i])
	return allocations
