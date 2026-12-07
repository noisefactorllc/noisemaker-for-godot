# migration.gd — 2.x forward-migration entries, alias EOL date, and draw-key helpers.
#
# Ports shaders/src/lang/migration-entries.js and ALIAS_EOL_DATE from
# shaders/src/lang/paramAliases.js.
extends RefCounted

const ALIAS_EOL_DATE := "2028-06-01"
const MIGRATION_REVISION := 5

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
