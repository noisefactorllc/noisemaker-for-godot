# orchestrator.gd — ties the compiler pipeline into a normalized render graph. Port of the REFERENCE
# shaders/src/runtime/compiler.js compileGraph() + tools/export-graph.mjs normalizeGraph() (the shape
# the backend loader consumes, docs/GRAPH-JSON-SCHEMA.md). Sources: upstream noisemaker +
# noisemaker-for-unity ONLY.
#
# build_graph(source, options) runs lex -> parse -> validate -> expand -> allocate_resources, wraps
# the result (id=hashSource, source, passes, programs, allocations, textures, renderSurface), then
# normalizes each pass to {passType, namespace, func, progName, defines, ...} and promotes
# compile-time-define globals out of uniforms into defines (by their DEFINE name).
#
# Instance-owned, constructed with an EffectRegistry (threaded to validator/expander + provides the
# define map). The whole pipeline is in-engine — no reference dependency at runtime.
extends RefCounted

const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
const ShadersPragma := preload("res://addons/noisemaker/compiler/lang/shaders_pragma.gd")
const Expander := preload("res://addons/noisemaker/compiler/graph/expander.gd")
const Resources := preload("res://addons/noisemaker/compiler/graph/resources.gd")
const ProgramCamera := preload("res://addons/noisemaker/compiler/graph/program_camera.gd")

var reg
var _legacy_registry_cache: Dictionary = {}

func _init(registry) -> void:
	reg = registry

# Compile DSL source into the normalized render graph.
# When the lexer/parser records a structured error or the validator collects a
# severity="error" diagnostic, the pipeline REJECTS before expansion and returns
# {"compileError": {stage, diagnostics: [<NM_COMPILE_DIAG lines>]}} instead of a renderable
# graph — the unknown-effect / malformed-syntax case can no longer reach rendering and surface
# only as a missing output surface. Structured stage contracts are unchanged: callers may still
# drive lexer/parser/validator directly, and warning-only diagnostics (S002/S008, P008-P010)
# do not reject (the valid corpus carries them).
func build_graph(source: String, options: Dictionary = {}) -> Dictionary:
	var tokens := Lexer.lex(source)
	if Lexer.get_last_diagnostic() != null:
		return _compile_rejection("lexer", [Lexer.get_last_diagnostic()])
	var parser := Parser.new()
	var ast = parser.parse_tokens(tokens)
	# P008-P010 are warning-severity and do not reject (the valid corpus carries them).
	# The parser records a single fail-first diagnostic per parse (structured parser
	# contract preserved): a program with several syntax errors surfaces them one
	# rejection at a time — fix the reported one and resubmit to see the next.
	var pdiag = parser.last_diagnostic
	if pdiag != null and (pdiag is Dictionary and str(pdiag.get("severity", "error")) == "error"):
		return _compile_rejection("parser", [pdiag])
	var active_reg = reg
	var legacy_edition: Dictionary = {}
	if ShadersPragma.is_legacy_1x_edition(ast):
		var edition := ShadersPragma.resolve_edition_source(ast["shaders"], options)
		if not bool(edition.get("ok", false)):
			return _compile_rejection("edition", [{
				"code": str(edition.get("code", ShadersPragma.ERR_LEGACY_EDITION_UNAVAILABLE)),
				"severity": "error",
				"message": str(edition.get("error", "Legacy 1.x shader edition unavailable")),
			}])
		var iso_reg: EffectRegistry = null
		if edition.has("definitions") and edition["definitions"] is Array:
			iso_reg = EffectRegistry.new()
			iso_reg.load_from_definitions(edition["definitions"])
		else:
			var eff_dir := str(edition.get("effectsDir", ""))
			var shd_dir := str(edition.get("shadersDir", ""))
			var cache_key := eff_dir + "|" + shd_dir
			if _legacy_registry_cache.has(cache_key):
				iso_reg = _legacy_registry_cache[cache_key]
			else:
				iso_reg = EffectRegistry.new()
				if not iso_reg.load_from_dir(eff_dir):
					return _compile_rejection("edition", [{
						"code": ShadersPragma.ERR_LEGACY_EDITION_UNAVAILABLE,
						"severity": "error",
						"message": "Failed to load legacy 1.x edition '%s'" % str(edition.get("version", "")),
					}])
				_legacy_registry_cache[cache_key] = iso_reg
		iso_reg.copy_user_effects_from(reg)
		active_reg = iso_reg
		legacy_edition = {
			"version": str(edition.get("version", "")),
			"resolvedVersion": str(edition.get("resolvedVersion", edition.get("version", ""))),
			"noisemakerRevision": str(edition.get("noisemakerRevision", "")),
			"precision": str(edition.get("precision", "")),
			"cdnPrefix": str(edition.get("cdnPrefix", "")),
			"addonDir": str(edition.get("addonDir", "")),
			"effectsDir": str(edition.get("effectsDir", "")),
			"shadersDir": str(edition.get("shadersDir", "")),
		}
	var validator := Validator.new(active_reg)
	var validated = validator.validate(ast)
	var errors: Array = []
	for d in validated.get("diagnostics", []):
		if d is Dictionary and str(d.get("severity", "")) == "error":
			errors.push_back(d)
	if not errors.is_empty():
		return _compile_rejection("validate", errors)
	# The program's one camera (compiler.js stage 1c): its camera statement or the default.
	# Literal fields are checked here; bound fields are evaluated each frame by the renderer.
	var camera := ProgramCamera.compile(validated, active_reg.enums.std())
	if camera.has("error"):
		return _compile_rejection("camera", [{"code": "", "severity": "error", "message": camera["error"]}])
	var expanded = Expander.new(active_reg).expand(validated, options)
	# compileGraph rejects when the expander reports errors (compiler.js
	# ERR_EXPANSION_FAILED): e.g. control-flow plans the runtime cannot execute.
	var expand_errors: Array = expanded.get("errors", []) if expanded.get("errors") is Array else []
	if not expand_errors.is_empty():
		return _compile_rejection("expand", expand_errors)
	var passes: Array = expanded["passes"]
	var programs: Dictionary = expanded["programs"]
	var allocations := Resources.allocate_resources(passes)
	var textures := _extract_texture_specs(passes, expanded["textureSpecs"])
	var graph := {
		"id": _hash_source(source),
		"source": source,
		"passes": passes,
		"programs": programs,
		"allocations": allocations,
		"textures": textures,
		"renderSurface": expanded["renderSurface"],
		"camera": camera,
	}
	if validated.has("seed"):
		graph["seed"] = validated["seed"]
	if validated.has("gamut"):
		graph["gamut"] = validated["gamut"]
	if validated.has("shaders"):
		graph["shaders"] = validated["shaders"]
	var normalized := _normalize_graph(graph, active_reg)
	if not legacy_edition.is_empty():
		normalized["legacyEdition"] = legacy_edition
	return normalized

# ---------------------------------------------------------------- diagnostic rejection

# Render an actionable NM_COMPILE_DIAG line per diagnostic and return the compileError envelope.
func _compile_rejection(stage: String, diagnostics: Array) -> Dictionary:
	var lines: Array = []
	for d in diagnostics:
		if d is Dictionary:
			var loc = d.get("location")
			var line = loc.get("line", "") if loc is Dictionary else ""
			var col = loc.get("column", "") if loc is Dictionary else ""
			var msg := ("NM_COMPILE_DIAG stage=%s code=%s severity=%s line=%s column=%s message=%s"
				% [stage, d.get("code", ""), d.get("severity", ""), line, col, d.get("message", "")])
			lines.push_back(msg)
			printerr(msg)
		else:
			var msg := "NM_COMPILE_DIAG stage=" + stage + " message=" + str(d)
			lines.push_back(msg)
			printerr(msg)
	return {"compileError": {"stage": stage, "diagnostics": lines}}

# ---------------------------------------------------------------- texture specs (compiler.js)

func _extract_texture_specs(passes: Array, texture_specs: Dictionary) -> Dictionary:
	var textures := {}
	for tex_id in texture_specs:
		var effect_spec = texture_specs[tex_id]
		var spec := {
			"width": effect_spec.get("width") if effect_spec.get("width") != null else "screen",
			"height": effect_spec.get("height") if effect_spec.get("height") != null else "screen",
			"format": effect_spec.get("format") if effect_spec.get("format") != null else "rgba16f",
			"usage": effect_spec["usage"].duplicate() if effect_spec.get("usage") != null else ["render", "sample", "copySrc", "copyDst"],
		}
		if effect_spec.get("is3D"):
			var depth = effect_spec.get("depth")
			if depth == null:
				depth = effect_spec.get("width") if effect_spec.get("width") != null else 64
			spec["depth"] = depth
			spec["is3D"] = true
			spec["usage"] = ["storage", "sample", "copySrc", "copyDst"]
			# Definition-level filtering policy for 3D textures ('nearest' or
			# 'linear'), copied verbatim like the reference (compiler.js
			# extractTextureSpecs). Upstream backends read this when
			# selecting the 3D sampling mode; this port's nm_backend does not
			# consume it yet (3D staging is inert until a definition authors it).
			if effect_spec.get("filter"):
				spec["filter"] = effect_spec["filter"]
		else:
			# 2D-only allocation policies. `mipmaps` allocates a full mip chain
			# that the pipeline regenerates after each frame that renders to the
			# texture. `persistent` preserves contents when the texture is
			# recreated at a new size (resize / parameter-driven recreation).
			if effect_spec.has("mipmaps"):
				spec["mipmaps"] = effect_spec["mipmaps"]
			if effect_spec.has("persistent"):
				spec["persistent"] = effect_spec["persistent"]
		textures[tex_id] = spec
	for p in passes:
		var outputs = p.get("outputs")
		if outputs is Dictionary:
			for tex_id in outputs.values():
				if tex_id is String and tex_id.begins_with("global_"):
					continue
				if textures.has(tex_id):
					continue
				textures[tex_id] = {"width": "screen", "height": "screen", "format": "rgba16f", "usage": ["render", "sample", "copySrc", "copyDst"]}
	for p in passes:
		var storage_targets = p.get("storageTextures")
		if not (storage_targets is Dictionary):
			continue
		for tex_id in storage_targets.values():
			if not (tex_id is String) or tex_id.begins_with("global_"):
				continue
			if textures.has(tex_id):
				var usage: Array = textures[tex_id]["usage"]
				if not usage.has("storage"):
					usage.append("storage")
			else:
				textures[tex_id] = {"width": "screen", "height": "screen", "format": "rgba16f", "usage": ["render", "sample", "storage", "copySrc", "copyDst"]}
	return textures

# ---------------------------------------------------------------- source hash (compiler.js)

# 32-bit signed hash -> base36 string, matching JS ((h<<5)-h)+c with `& h` ToInt32 each step.
func _hash_source(source: String) -> String:
	var hash := 0
	for i in range(source.length()):
		var ch := source.unicode_at(i)
		var shifted := _to_int32(hash << 5)
		hash = (shifted - hash) + ch
		hash = _to_int32(hash)
	return _to_base36(hash)

func _to_int32(x: int) -> int:
	x = x & 0xFFFFFFFF
	if x >= 0x80000000:
		x -= 0x100000000
	return x

func _to_base36(n: int) -> String:
	if n == 0:
		return "0"
	var neg := n < 0
	var x := abs(n)
	const DIGITS := "0123456789abcdefghijklmnopqrstuvwxyz"
	var s := ""
	while x > 0:
		s = DIGITS[x % 36] + s
		x = x / 36
	return ("-" + s) if neg else s

# ---------------------------------------------------------------- normalization (export-graph.mjs)

func _normalize_graph(graph: Dictionary, active_reg = null) -> Dictionary:
	var programs: Dictionary = graph.get("programs", {})
	var eff_reg = active_reg if active_reg != null else reg
	var define_map: Dictionary = eff_reg.define_map()
	var norm_passes: Array = []
	for p in graph.get("passes", []):
		norm_passes.push_back(_normalize_pass(p, programs, define_map))
	var normalized := {
		"id": graph["id"],
		"source": graph["source"],
		"renderSurface": graph.get("renderSurface"),
		"passes": norm_passes,
		"allocations": graph.get("allocations", {}),
		"textures": graph.get("textures", {}),
		"programs": _normalize_programs(programs),
		"camera": graph.get("camera"),
	}
	if graph.has("seed"):
		normalized["seed"] = graph["seed"]
	if graph.has("gamut"):
		normalized["gamut"] = graph["gamut"]
	if graph.has("shaders"):
		normalized["shaders"] = graph["shaders"]
	return normalized

func _derive_prog_name(p: Dictionary) -> String:
	var raw = p.get("program")
	var s: String = raw if raw is String else ""
	if p.get("nodeId"):
		var node_prefix := "%s_" % p["nodeId"]
		if s.begins_with(node_prefix):
			s = s.substr(node_prefix.length())
	var suffix_idx := s.find("__")
	if suffix_idx > 0:
		s = s.substr(0, suffix_idx)
	if s == "":
		s = p.get("effectFunc") if p.get("effectFunc") else "main"
	return s

static var _INT_TEXT := RegEx.create_from_string("^-?\\d+$")

func _defines_for_pass(p: Dictionary, programs: Dictionary) -> Dictionary:
	var out := {}
	var prog = programs.get(p.get("program"))
	var d = prog.get("defines") if prog is Dictionary else null
	if d is Dictionary:
		out.merge(d)
	# Recover pass-level defines (pointsRender/pointsBillboardRender's per-viewMode deposit
	# variants) from the `__KEY_val` run of pass.program, as tools/export-graph.mjs
	# definesForPass does: the reference expander never sets pass.defines, and the
	# `programs` lookup above stays inert for this port (no effect JSON carries a `shaders`
	# key). nm_backend.gd's execute_pass() reads the resulting `defines` off the pass.
	var raw = p.get("program")
	var s: String = raw if raw is String else ""
	if p.get("nodeId"):
		var node_prefix := "%s_" % p["nodeId"]
		if s.begins_with(node_prefix):
			s = s.substr(node_prefix.length())
	var suffix_idx := s.find("__")
	if suffix_idx >= 0:
		for seg in s.substr(suffix_idx).split("__"):
			if seg.is_empty():
				continue
			var idx: int = seg.rfind("_")
			if idx < 0:
				continue
			var key: String = seg.substr(0, idx)
			var val: String = seg.substr(idx + 1)
			if _INT_TEXT.search(val) != null:
				out[key] = int(val)
			elif val.is_valid_float() and is_equal_approx(float(int(val)), float(val)):
				# An integral float suffix ("3.0") names the same variant as the
				# integer define the shader actually receives.
				out[key] = int(float(val))
			else:
				out[key] = val
	return out

func _normalize_pass(p: Dictionary, programs: Dictionary, define_map: Dictionary) -> Dictionary:
	var is_blit = p.get("type") == "blit" or p.get("program") == "blit" or p.get("effectFunc") == "blit"
	var out := {
		"id": p.get("id"),
		"passType": "blit" if is_blit else "effect",
		"namespace": null if is_blit else p.get("effectNamespace"),
		"func": "blit" if is_blit else p.get("effectFunc"),
		"progName": "blit" if is_blit else _derive_prog_name(p),
		"program": p.get("program"),
		"defines": {} if is_blit else _defines_for_pass(p, programs),
		"inputs": p.get("inputs", {}),
		"outputs": p["outputs"] if p.get("outputs") is Dictionary and not p["outputs"].is_empty() else p.get("storageTextures", {}),
		"uniforms": (p.get("uniforms", {}) as Dictionary).duplicate(true),
		"uniformSpecs": p.get("uniformSpecs", {}),
	}

	# promote compile-time-define globals from uniforms into defines (by DEFINE name)
	if not is_blit:
		var dm = define_map.get("%s.%s" % [p.get("effectNamespace"), p.get("effectFunc")])
		if dm is Dictionary:
			for global_key in dm:
				var define_name = dm[global_key]
				if out["uniforms"].has(global_key):
					var v = out["uniforms"][global_key]
					out["defines"][define_name] = (1 if v else 0) if v is bool else int(v)
					out["uniforms"].erase(global_key)

	# optional execution modifiers (only when present)
	for opt_key in ["drawMode", "count", "countUniform", "drawBuffers", "blend", "repeat", "clear", "conditions", "storageTextures", "viewport"]:
		if p.has(opt_key):
			out[opt_key] = p[opt_key]

	# metadata
	out["effectKey"] = p.get("effectKey")
	out["nodeId"] = p.get("nodeId")
	if p.has("stepIndex"):
		out["stepIndex"] = p["stepIndex"]
	if p.has("inheritsVolumeSize"):
		out["inheritsVolumeSize"] = p["inheritsVolumeSize"]
	if p.has("inheritsStateSize"):
		out["inheritsStateSize"] = p["inheritsStateSize"]
	out["scopedParams"] = p.get("scopedParams")
	return out

func _normalize_programs(programs: Dictionary) -> Dictionary:
	var out := {}
	for id in programs:
		var prog = programs[id]
		out[id] = {
			"uniformLayout": prog.get("uniformLayout", {}) if prog is Dictionary else {},
			"defines": prog.get("defines", {}) if prog is Dictionary else {},
		}
	return out
