# migration.gd — 2.x forward-migration entries, alias EOL date, and draw-key helpers.
#
# Ports shaders/src/lang/migration-entries.js and ALIAS_EOL_DATE from
# shaders/src/lang/paramAliases.js.
extends RefCounted

const ALIAS_EOL_DATE := "2028-06-01"
const MIGRATION_REVISION := 9

const MIGRATION_ENTRIES := [
	{"revision": 1, "kind": "rule", "name": "camera"},
	{"revision": 2, "kind": "rule", "name": "moveEffects"},
	{"revision": 2, "kind": "renameEffect", "from": "classicNoisedeck.cellRefract", "to": "filter.cellRefract"},
	{"revision": 2, "kind": "renameEffect", "from": "classicNoisedeck.coalesce", "to": "mixer.coalesce"},
	{"revision": 2, "kind": "renameEffect", "from": "classicNoisedeck.composite", "to": "mixer.composite"},
	{"revision": 2, "kind": "renameEffect", "from": "classicNoisedeck.kaleido", "to": "filter.kaleido"},
	{"revision": 2, "kind": "renameEffect", "from": "classicNoisedeck.refract", "to": "filter.refract"},
	{"revision": 3, "kind": "rule", "name": "discreteInts"},
	{"revision": 4, "kind": "rule", "name": "inputTextures"},
	{"revision": 4, "kind": "renameParam", "op": "filter.lighting", "from": "heightMap", "to": "heightTex"},
	{"revision": 4, "kind": "renameParam", "op": "filter.parallax", "from": "heightMap", "to": "heightTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.alphaMask", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.applyMode", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.blendMode", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.cellSplit", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.centerMask", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.coalesce", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.composite", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.distortion", "from": "tex", "to": "displacementTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.focusBlur", "from": "tex", "to": "depthTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "source", "to": "baseTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "layer0_tex", "to": "layer0Tex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "layer1_tex", "to": "layer1Tex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "layer2_tex", "to": "layer2Tex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "layer3_tex", "to": "layer3Tex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "layer4_tex", "to": "layer4Tex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "layer5_tex", "to": "layer5Tex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "layer6_tex", "to": "layer6Tex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.mashup", "from": "layer7_tex", "to": "layer7Tex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.patternMix", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.shadow", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.shapeMask", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.split", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.thresholdMix", "from": "tex", "to": "blendTex"},
	{"revision": 4, "kind": "renameParam", "op": "mixer.uvRemap", "from": "tex", "to": "uvTex"},
	{"revision": 4, "kind": "renameParam", "op": "render.pointsBillboardRender", "from": "tex", "to": "spriteTex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.cellularAutomata", "from": "tex", "to": "seedTex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.mnca", "from": "tex", "to": "seedTex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.navierStokes", "from": "tex", "to": "forceTex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.reactionDiffusion", "from": "tex", "to": "seedTex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.remap", "from": "zone0_tex", "to": "zone0Tex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.remap", "from": "zone1_tex", "to": "zone1Tex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.remap", "from": "zone2_tex", "to": "zone2Tex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.remap", "from": "zone3_tex", "to": "zone3Tex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.remap", "from": "zone4_tex", "to": "zone4Tex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.remap", "from": "zone5_tex", "to": "zone5Tex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.remap", "from": "zone6_tex", "to": "zone6Tex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.remap", "from": "zone7_tex", "to": "zone7Tex"},
	{"revision": 4, "kind": "renameParam", "op": "synth.subdivide", "from": "tex", "to": "colorTex"},
	{"revision": 4, "kind": "renameParam", "op": "synth3d.cellularAutomata3d", "from": "source", "to": "seedVol"},
	{"revision": 4, "kind": "renameParam", "op": "synth3d.cellularAutomata3d", "from": "geoSource", "to": "seedGeo"},
	{"revision": 4, "kind": "renameParam", "op": "synth3d.heightmap3d", "from": "tex", "to": "colorTex"},
	{"revision": 4, "kind": "renameParam", "op": "synth3d.reactionDiffusion3d", "from": "source", "to": "seedVol"},
	{"revision": 4, "kind": "renameParam", "op": "synth3d.reactionDiffusion3d", "from": "geoSource", "to": "seedGeo"},
	{"revision": 5, "kind": "rule", "name": "meshAndLitCamera"},
	{"revision": 6, "kind": "rule", "name": "mergeClassicNoise"},
	{"revision": 6, "kind": "mergeEffect", "from": "classicNoisedeck.noise", "to": "synth.noise"},
	{"revision": 6, "kind": "mergeEffect", "from": "synth.noise", "to": "synth.noise"},
	{"revision": 6, "kind": "renameParam", "op": "classicNoisedeck.noise", "from": "xScale", "to": "scaleX"},
	{"revision": 6, "kind": "renameParam", "op": "classicNoisedeck.noise", "from": "yScale", "to": "scaleY"},
	{"revision": 6, "kind": "splitParam", "fromOp": "classicNoisedeck.noise", "fromParam": "refractAmt", "toOp": "filter.refract", "toParam": "amount"},
	{"revision": 6, "kind": "splitParam", "fromOp": "classicNoisedeck.noise", "fromParam": "kaleido", "toOp": "filter.kaleido", "toParam": "sides"},
	{"revision": 6, "kind": "splitParam", "fromOp": "classicNoisedeck.noise", "fromParam": "metric", "toOp": "filter.kaleido", "toParam": "metric"},
	{"revision": 6, "kind": "splitParam", "fromOp": "classicNoisedeck.noise", "fromParam": "palette", "toOp": "filter.palette", "toParam": "index"},
	{"revision": 6, "kind": "splitParam", "fromOp": "classicNoisedeck.noise", "fromParam": "cyclePalette", "toOp": "filter.palette", "toParam": "rotation"},
	{"revision": 6, "kind": "splitParam", "fromOp": "classicNoisedeck.noise", "fromParam": "rotatePalette", "toOp": "filter.palette", "toParam": "offset"},
	{"revision": 6, "kind": "splitParam", "fromOp": "classicNoisedeck.noise", "fromParam": "repeatPalette", "toOp": "filter.palette", "toParam": "repeat"},
	{"revision": 7, "kind": "rule", "name": "retireClassicEffects", "pragmaFirst": true},
	{"revision": 8, "kind": "rule", "name": "mergeClassicShapes"},
	{"revision": 8, "kind": "mergeEffect", "from": "classicNoisedeck.shapes", "to": "synth.shape"},
	{"revision": 8, "kind": "mergeEffect", "from": "synth.shape", "to": "synth.shape"},
	{"revision": 8, "kind": "splitParam", "fromOp": "classicNoisedeck.shapes", "fromParam": "palette", "toOp": "filter.palette", "toParam": "index"},
	{"revision": 8, "kind": "splitParam", "fromOp": "classicNoisedeck.shapes", "fromParam": "cyclePalette", "toOp": "filter.palette", "toParam": "rotation"},
	{"revision": 8, "kind": "splitParam", "fromOp": "classicNoisedeck.shapes", "fromParam": "rotatePalette", "toOp": "filter.palette", "toParam": "offset"},
	{"revision": 8, "kind": "splitParam", "fromOp": "classicNoisedeck.shapes", "fromParam": "repeatPalette", "toOp": "filter.palette", "toParam": "repeat"},
	{"revision": 9, "kind": "rule", "name": "mergeClassicCellNoise"},
	{"revision": 9, "kind": "mergeEffect", "from": "classicNoisedeck.cellNoise", "to": "synth.cell"},
	{"revision": 9, "kind": "mergeEffect", "from": "synth.cell", "to": "synth.cell"},
	{"revision": 9, "kind": "renameParam", "op": "classicNoisedeck.cellNoise", "from": "smooth", "to": "cellSmooth"},
	{"revision": 9, "kind": "splitEffect", "fromOp": "classicNoisedeck.cellNoise", "toOp": "filter.invert"},
	{"revision": 9, "kind": "splitParam", "fromOp": "classicNoisedeck.cellNoise", "fromParam": "palette", "toOp": "filter.palette", "toParam": "index"},
	{"revision": 9, "kind": "splitParam", "fromOp": "classicNoisedeck.cellNoise", "fromParam": "cyclePalette", "toOp": "filter.palette", "toParam": "rotation"},
	{"revision": 9, "kind": "splitParam", "fromOp": "classicNoisedeck.cellNoise", "fromParam": "rotatePalette", "toOp": "filter.palette", "toParam": "offset"},
	{"revision": 9, "kind": "splitParam", "fromOp": "classicNoisedeck.cellNoise", "fromParam": "repeatPalette", "toOp": "filter.palette", "toParam": "repeat"},
]

static func revision_of(entries: Array) -> int:
	var best := 0
	for entry in entries:
		if entry is Dictionary:
			best = max(best, int(entry.get("revision", 0)))
	return best

static func _renames_effect(entry: Dictionary) -> bool:
	var k := str(entry.get("kind", ""))
	return k == "renameEffect" or k == "mergeEffect"

static func _op_chain(op: String, entries: Array) -> Array:
	var chain := [op]
	while true:
		var name: String = chain[chain.size() - 1]
		var found: Array = []
		for entry in entries:
			if entry is Dictionary and _renames_effect(entry) and str(entry.get("to", "")) == name:
				found.append(entry)
		if found.size() != 1:
			return chain
		var prev := str(found[0].get("from", ""))
		if chain.has(prev):
			return chain
		chain.append(prev)
	return chain

static func draw_key_effect_name(op: String, entries: Array = MIGRATION_ENTRIES) -> String:
	var chain := _op_chain(op, entries)
	return str(chain[chain.size() - 1])

static func draw_key_param_name(op: String, param: String, entries: Array = MIGRATION_ENTRIES) -> String:
	var ops := {}
	for o in _op_chain(op, entries):
		ops[o] = true
	var name := param
	var seen := {name: true}
	while true:
		var found: Array = []
		for entry in entries:
			if entry is Dictionary and str(entry.get("kind", "")) == "renameParam" and ops.has(str(entry.get("op", ""))) and str(entry.get("to", "")) == name:
				found.append(entry)
		if found.size() != 1:
			return name
		var prev := str(found[0].get("from", ""))
		if seen.has(prev):
			return name
		name = prev
		seen[name] = true
	return name

static func moved_effect_target(op: String, entries: Array = MIGRATION_ENTRIES):
	var cur := op
	var seen := {cur: true}
	var moved := false
	while true:
		var found: Array = []
		for entry in entries:
			if entry is Dictionary and _renames_effect(entry) and str(entry.get("from", "")) == cur:
				found.append(entry)
		if found.size() != 1:
			return cur if moved else null
		var nxt := str(found[0].get("to", ""))
		if seen.has(nxt):
			return cur if moved else null
		cur = nxt
		seen[cur] = true
		moved = true
	return cur if moved else null

static func renamed_input_aliases_for(op: String, entries: Array = MIGRATION_ENTRIES) -> Dictionary:
	var ops := {}
	for o in _op_chain(op, entries):
		ops[o] = true
	var out := {}
	for entry in entries:
		if entry is Dictionary and str(entry.get("kind", "")) == "renameParam" and ops.has(str(entry.get("op", ""))):
			out[str(entry["from"])] = str(entry["to"])
	return out

static func is_merge_or_rename_origin(origin_op, op, entries: Array = MIGRATION_ENTRIES) -> bool:
	if not (origin_op is String) or origin_op == "" or not (op is String) or op == "":
		return false
	var visited := {origin_op: true}
	var queue := [origin_op]
	while not queue.is_empty():
		var current: String = queue.pop_front()
		for entry in entries:
			if not (entry is Dictionary) or not _renames_effect(entry) or str(entry.get("from", "")) != current:
				continue
			var to := str(entry.get("to", ""))
			if to == op:
				return true
			if not visited.has(to):
				visited[to] = true
				queue.append(to)
	return false

static func _matches_split_target(entry, origin_op: String, op: String, entries: Array) -> bool:
	if not (entry is Dictionary):
		return false
	var kind := str(entry.get("kind", ""))
	if kind != "splitParam" and kind != "splitEffect":
		return false
	var from_op := str(entry.get("fromOp", ""))
	var to_op := str(entry.get("toOp", ""))
	return (from_op == origin_op or is_merge_or_rename_origin(origin_op, from_op, entries)) \
		and (to_op == op or is_merge_or_rename_origin(to_op, op, entries))

static func is_valid_split_origin(origin_op, op, entries: Array = MIGRATION_ENTRIES) -> bool:
	if not (origin_op is String) or origin_op == "" or not (op is String) or op == "":
		return false
	for entry in entries:
		if _matches_split_target(entry, origin_op, op, entries):
			return true
	return false

static func is_valid_draw_origin(origin_op, op, entries: Array = MIGRATION_ENTRIES) -> bool:
	return is_merge_or_rename_origin(origin_op, op, entries) or is_valid_split_origin(origin_op, op, entries)

static func draw_key_split_param_name(origin_op: String, op: String, param: String, entries: Array = MIGRATION_ENTRIES) -> String:
	for entry in entries:
		if entry is Dictionary and str(entry.get("kind", "")) == "splitParam" \
				and _matches_split_target(entry, origin_op, op, entries) and str(entry.get("toParam", "")) == param:
			return draw_key_param_name(origin_op, str(entry.get("fromParam", "")), entries)
	return draw_key_param_name(origin_op, param, entries)
