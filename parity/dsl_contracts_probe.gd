extends SceneTree
# Exercises the compiler contracts this port took from the reference: surface
# identifiers that start with a reference prefix, vec2 validation and default
# cloning, non-finite numeric/vector/color/array fallbacks, and palette index
# rejection. Emits one DSL_CONTRACTS: JSON line; parity/test_dsl_contracts.py
# judges it. No reference checkout is needed.

const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
const PaletteExpansion := preload("res://addons/noisemaker/compiler/graph/palette_expansion.gd")

const SEARCH := "search synth\n"

var _reg

func _compile(src: String) -> Dictionary:
	var toks := Lexer.lex(src)
	if Lexer.last_diagnostic != null:
		return {"ok": false, "stage": "lex", "error": Lexer.last_error}
	var p := Parser.new()
	var ast = p.parse_tokens(toks)
	if p.last_diagnostic != null:
		return {"ok": false, "stage": "parse", "error": p.last_error}
	var v := Validator.new(_reg)
	var res = v.validate(ast)
	var diagnostics: Array = []
	for d in res.get("diagnostics", []):
		diagnostics.append({"code": d.get("code"), "message": d.get("message")})
	var args := {}
	var plans = res.get("plans", [])
	if plans is Array and plans.size() > 0 and plans[0].get("chain") is Array and plans[0]["chain"].size() > 0:
		args = plans[0]["chain"][0].get("args", {})
	return {"ok": true, "diagnostics": diagnostics, "args": args}

func _init() -> void:
	_reg = EffectRegistry.new()
	_reg.load_all()
	var out := {}

	# 1. Identifiers that begin with a surface-reference prefix stay one IDENT.
	var names := ["o0_mix", "s1_scale", "s2d", "vol1_thresh", "geo0_scale", "xyz0_pos", "vel0_damp", "rgba0_tint", "mesh0_rot", "o8_val"]
	var lexed := {}
	for name in names:
		var tokens: Array = []
		for t in Lexer.lex("let %s = 1" % name):
			tokens.append([t.type, t.lexeme])
		lexed[name] = tokens
	out["identifiers"] = lexed
	var refs := {}
	for ref in ["o0", "s1", "vol2", "geo3", "xyz1", "vel1", "rgba1", "mesh1"]:
		var tokens: Array = []
		for t in Lexer.lex("read(%s)" % ref):
			tokens.append([t.type, t.lexeme])
		refs[ref] = tokens
	out["references"] = refs

	# 2. Validator contracts.
	out["media_omitted"] = _compile(SEARCH + "media().write(o0)\nrender(o0)\n")
	out["media_vec2"] = _compile(SEARCH + "media(imageSize: vec2(1024, 2048)).write(o0)\nrender(o0)\n")
	out["media_scalar"] = _compile(SEARCH + "media(imageSize: 5).write(o0)\nrender(o0)\n")
	out["media_string"] = _compile(SEARCH + "media(imageSize: \"bad\").write(o0)\nrender(o0)\n")
	out["media_ident"] = _compile(SEARCH + "media(imageSize: missingVar).write(o0)\nrender(o0)\n")
	out["media_nonfinite"] = _compile(SEARCH + "media(imageSize: vec2(1 / 0, 0 / 0)).write(o0)\nrender(o0)\n")
	out["numeric_nonfinite"] = _compile(SEARCH + "noise(seed: 1 / 0).write(o0)\nrender(o0)\n")
	out["vec3_nonfinite"] = _compile(SEARCH + "solid(color: vec3(1 / 0, 0 / 0, 0)).write(o0)\nrender(o0)\n")
	out["vec4_nonfinite"] = _compile(SEARCH + "solid(color: vec4(1 / 0, 0 / 0, 0, 1)).write(o0)\nrender(o0)\n")
	out["array_nonfinite"] = _compile(SEARCH + "solid(color: [1 / 0, 0 / 0, 0]).write(o0)\nrender(o0)\n")

	# 3. Separate compiles must not share an omitted default array.
	var first = _compile(SEARCH + "media().write(o0)\nrender(o0)\n")
	var second = _compile(SEARCH + "media().write(o0)\nrender(o0)\n")
	var first_size = first.get("args", {}).get("imageSize", [])
	if first_size is Array and first_size.size() == 2:
		first_size[0] = 123
	out["cloned_defaults"] = {
		"first": first.get("args", {}).get("imageSize"),
		"second": second.get("args", {}).get("imageSize"),
	}

	# 4. Palette expansion rejects non-integer and non-finite indices.
	var palettes := {}
	for probe in [{"k": "int", "v": 12}, {"k": "integral_float", "v": 12.0}, {"k": "fraction", "v": 2.5},
			{"k": "infinite", "v": INF}, {"k": "nan", "v": NAN}, {"k": "zero", "v": 0}, {"k": "negative", "v": -1},
			{"k": "over", "v": 56}]:
		var expanded = PaletteExpansion.expand_palette(probe["v"])
		palettes[probe["k"]] = null if expanded == null else "expanded"
	out["palettes"] = palettes

	print("DSL_CONTRACTS:", JSON.stringify(out))
	quit(0)
