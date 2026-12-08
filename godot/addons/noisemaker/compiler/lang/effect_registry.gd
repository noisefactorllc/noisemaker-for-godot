# effect_registry.gd — effect + op registry. Port of the REFERENCE load-time registration in
# renderer/canvas.js registerEffectWithRuntime() (with runtime/registry.js, lang/ops.js,
# lang/effectAliases.js, lang/enums.js). Sources: upstream noisemaker +
# noisemaker-for-unity ONLY.
#
# For every effect definition JSON under res://addons/noisemaker/effects/<ns>/<func>.json this
# builds the same structures the reference canvas builds when it registers effects at load:
#
#   _effects  : lookup map. Each def registered under the reference's four keys —
#                   func | <ns>.<func> | <ns>/<func> | <ns>.<func>
#               (key 4 duplicates key 2; "<ns>/<func>" uses the effect dir name, which == func for
#               every effect in the catalog). Consumed by the expander via get_effect().
#   _ops      : op-spec map  "<ns>.<func>" -> {"name", "args":[...]}.  args is derived from `globals`
#               exactly as canvas.js does (vec4->color, choices->derived enumPath, enum passthrough,
#               undefined fields omitted). Consumed by the validator.
#   _effect_aliases : "<ns>.<func>" -> replacementName  for hidden+deprecatedBy effects
#               (validator checkEffectAlias deprecation warnings).
#   enums (owned Enums instance): effect `choices` registered as nested leaves
#               <ns>.<func>.<key>.<choice>, mirroring canvas's choicesToRegister + mergeIntoEnums.
#
# Instance-owned, no static state (the reference uses module globals; the live runtime builds ONE
# registry and threads it to the validator + expander). load_all() is idempotent per instance.
#
# PARITY NOTES:
#   - Bare op names (e.g. `noise()`) resolve in the validator via the program's namespace search
#     order against the OPS table (ops["<ns>.<func>"]), NOT via the bare-`func` effect key. So the
#     two bare-func collisions in the catalog (noise, noise3d) are cosmetic for the compile path;
#     the parity-critical surfaces are _ops and the enums choice tree, both keyed by <ns>.<func>.
#   - sanitizeEnumName never produces an alias on the current catalog (all 1750 non-colon choice
#     names are already valid identifiers); it is ported faithfully for completeness.
extends RefCounted

const Enums := preload("res://addons/noisemaker/compiler/lang/enums.gd")
const NMHash := preload("res://addons/noisemaker/runtime/nm_hash.gd")

const EFFECTS_DIR := "res://addons/noisemaker/effects"
const PORTABLE_FORMAT := "noisemaker-portable-effect"
const PORTABLE_VERSION := 2
const LOOP_LEVELS := ["noise", "exact"]
const DEFAULT_LOOP_LEVEL := "noise"
const TILING_MODES := ["exact", "overlap", "none"]
const UNSET_BEHAVIORS := ["chain", "black", "own", "named"]
const INPUT_TEXTURE_TYPES := ["surface", "volume", "geometry"]
const COOPERATING_GROUP_ROLES := ["owner", "writer", "reader", "reader-writer", "host-filled"]
const COOPERATING_RESOURCE_ROLES := ["read", "write", "read-write", "host-filled"]

static func effective_loop_level(def: Dictionary) -> String:
	var level = def.get("loopLevel")
	if level is String and LOOP_LEVELS.has(level):
		return level
	return DEFAULT_LOOP_LEVEL

static func is_seed_param(param_name: String, spec = null) -> bool:
	if param_name == "seed":
		return true
	return spec is Dictionary and spec.get("inheritsSeed") is bool and spec["inheritsSeed"] == true

static func _is_exact_int(v) -> bool:
	if typeof(v) == TYPE_INT:
		return true
	if typeof(v) == TYPE_FLOAT:
		return not is_nan(v) and not is_inf(v) and floor(v) == v
	return false

static func _is_finite_num(v) -> bool:
	if typeof(v) == TYPE_INT:
		return true
	if typeof(v) == TYPE_FLOAT:
		return not is_nan(v) and not is_inf(v)
	return false

static func validate_definition_version(def: Dictionary) -> String:
	if def.has("formatVersion"):
		var fv = def["formatVersion"]
		if typeof(fv) == TYPE_BOOL or not _is_exact_int(fv) or int(fv) < 1 or int(fv) > PORTABLE_VERSION:
			return "unsupported formatVersion %s (supported: 1..%d)" % [str(fv), PORTABLE_VERSION]
	if def.has("format"):
		if not (def["format"] is String) or def["format"] != PORTABLE_FORMAT:
			return "unsupported format %s (expected \"%s\")" % [str(def["format"]), PORTABLE_FORMAT]
		var ver = def.get("version")
		if typeof(ver) == TYPE_BOOL or not _is_exact_int(ver) or int(ver) != PORTABLE_VERSION:
			return "unsupported Portable version %s (expected %d)" % [str(ver), PORTABLE_VERSION]
	return ""

# An effect is a STARTER (valid as a chain root, needs no pipeline input) iff none of its passes
# consumes one of these upstream-surface inputs. This mirrors tools/export-graph.mjs — the rule the
# real graph-producing path uses, NOT the per-effect `starter` flag (e.g. mixer.channelCombine has
# starter:false but takes its inputs via surface kwargs, so it IS a starter and renders).
const _STARTER_INPUT_SENTINELS := ["inputTex", "inputTex3d", "src", "o0", "o1"]

var enums: Enums
var _effects: Dictionary        # lookup key -> effect def (Dictionary)
var _ops: Dictionary            # "<ns>.<func>" -> {name, args}
var _effect_aliases: Dictionary # "<ns>.<func>" -> replacement name
var _param_aliases: Dictionary  # "<ns>.<func>" -> { oldParamName: newParamName }
var _starter_ops: Dictionary    # set of "<ns>.<func>" that are starters (value = true)
var _define_map: Dictionary     # "<ns>.<func>" -> {globalKey: DEFINE_NAME} for compile-time defines
var _loaded := false

func _init() -> void:
	enums = Enums.new()
	_effects = {}
	_ops = {}
	_effect_aliases = {}
	_param_aliases = {}
	_starter_ops = {}
	_define_map = {}

# ---------------------------------------------------------------- public lookups

# Effect definition lookup (the expander's getEffect). Returns the def Dictionary or null.
func get_effect(name: String):
	return _effects.get(name)

# Op-spec lookup (the validator's ops[name]). Returns {name, args} or null.
func get_op(name: String):
	return _ops.get(name)

func ops_table() -> Dictionary:
	return _ops

# Set of registered starter ops ("<ns>.<func>" -> true). The validator's isStarterOp consults this.
func starter_ops() -> Dictionary:
	return _starter_ops

func is_starter_registered(name: String) -> bool:
	return _starter_ops.has(name)

# "<ns>.<func>" -> {globalKey: DEFINE_NAME} for compile-time-define globals (orchestrator promotion).
func define_map() -> Dictionary:
	return _define_map

func effect_aliases() -> Dictionary:
	return _effect_aliases

func param_aliases() -> Dictionary:
	return _param_aliases

# Map every registered lookup key to its def's "<ns>.<func>" fingerprint (for parity inspection).
func effect_key_fingerprints() -> Dictionary:
	var out := {}
	for k in _effects:
		var d: Dictionary = _effects[k]
		out[k] = "%s.%s" % [d.get("namespace", ""), d.get("func", "")]
	return out

# ---------------------------------------------------------------- loading

# Load every effect JSON from the built-in EFFECTS_DIR and register it. Idempotent per instance.
func load_all() -> void:
	if _loaded:
		return
	load_from_dir(EFFECTS_DIR)

# Load every effect JSON under `effects_dir` into this registry instance without touching globals.
func load_from_dir(effects_dir: String) -> bool:
	if _loaded:
		return true
	var nd := DirAccess.open(effects_dir)
	if nd == null:
		push_error("EffectRegistry: cannot open " + effects_dir)
		return false
	_loaded = true
	for rel in _list_effect_files_in(effects_dir):
		var def := _read_json(effects_dir.path_join(rel))
		if def.is_empty():
			continue
		_register_effect(def)
	return true

# Register an explicit array of effect definition dictionaries into this isolated instance.
func load_from_definitions(defs: Array) -> bool:
	if _loaded:
		return true
	_loaded = true
	for item in defs:
		if item is Dictionary:
			_register_effect(item)
	return true

# Overlay runtime-registered `user.*` Portable effects from `source_reg` into this isolated instance
# without mutating `source_reg` or falling back to 2.x catalog effects.
func copy_user_effects_from(source_reg) -> void:
	if source_reg == null:
		return
	var seen := {}
	for k in source_reg._effects:
		var def = source_reg._effects[k]
		if not (def is Dictionary):
			continue
		if str(def.get("namespace", "")) != "user":
			continue
		var fn := str(def.get("func", ""))
		if fn.is_empty() or seen.has(fn) or _effects.has("user." + fn):
			continue
		seen[fn] = true
		_register_effect(def)

# Sorted ["<ns>/<file>.json", ...] — deterministic registration order (the gate's oracle sorts the
# same way, so the two cosmetic bare-func collisions resolve identically on both sides).
func _list_effect_files() -> Array:
	return _list_effect_files_in(EFFECTS_DIR)

func _list_effect_files_in(effects_dir: String) -> Array:
	var out: Array = []
	var nd := DirAccess.open(effects_dir)
	if nd == null:
		push_error("EffectRegistry: cannot open " + effects_dir)
		return out
	for ns in nd.get_directories():
		var sd := DirAccess.open(effects_dir.path_join(ns))
		if sd == null:
			continue
		for fn in sd.get_files():
			if fn.ends_with(".json"):
				out.append(ns + "/" + fn)
	out.sort()
	return out

func _read_json(path: String) -> Dictionary:
	var txt := FileAccess.get_file_as_string(path)
	if txt.is_empty():
		return {}
	var parsed = JSON.parse_string(txt)
	return parsed if parsed is Dictionary else {}

# Mirror of renderer/canvas.js registerEffectWithRuntime().
func _register_effect(def: Dictionary) -> void:
	var ver_err := validate_definition_version(def)
	if not ver_err.is_empty():
		push_error("EffectRegistry: " + ver_err)
		return
	var field_err := validate_definition_fields(def)
	if not field_err.is_empty():
		push_error("EffectRegistry: " + field_err)
		return
	var ns: String = def.get("namespace", "")
	var fn: String = def.get("func", "")
	if fn == "":
		return
	var registered := def
	var raw_passes = def.get("passes")
	if raw_passes is Dictionary:
		var norm_passes: Array = []
		for pk in raw_passes:
			var item: Dictionary = raw_passes[pk].duplicate(true)
			item["name"] = pk
			norm_passes.append(item)
		registered = def.duplicate(true)
		registered["passes"] = norm_passes
	# effect dir name == func for the whole catalog, so the "<ns>/<name>" key uses func.
	var effect_name := fn

	# four lookup keys (key 4 duplicates key 2; reference registers it redundantly).
	_effects[fn] = registered
	_effects[ns + "." + fn] = registered
	_effects[ns + "/" + effect_name] = registered
	_effects[ns + "." + effect_name] = registered

	# op-spec: args derived from globals -----------------------------------
	var globals = registered.get("globals", {})
	var args: Array = []
	if globals is Dictionary:
		for key in globals:
			var spec = globals[key]
			if not (spec is Dictionary):
				continue
			# enumPath = spec.enum || spec.enumPath
			var enum_path = spec.get("enum")
			if enum_path == null or enum_path == "":
				enum_path = spec.get("enumPath")
			var choices = spec.get("choices")
			# derive enumPath from choices + register the choice leaves
			if choices != null and (enum_path == null or enum_path == ""):
				enum_path = "%s.%s.%s" % [ns, fn, key]
				for cname in choices:
					if cname.ends_with(":"):
						continue
					enums.register_choice([ns, fn, key, cname], choices[cname])
					var sanitized := sanitize_enum_name(cname)
					if sanitized != "" and sanitized != cname:
						enums.register_choice([ns, fn, key, sanitized], choices[cname])
			# build the arg, omitting JS-undefined fields (so it matches the oracle's
			# JSON.stringify, which drops undefined-valued keys).
			var arg := {"name": key}
			if spec.has("type"):
				arg["type"] = "color" if spec["type"] == "vec4" else spec["type"]
			if spec.has("default"):
				arg["default"] = spec["default"]
			if enum_path != null and enum_path != "":
				arg["enum"] = enum_path
				arg["enumPath"] = enum_path
			if spec.has("min"):
				arg["min"] = spec["min"]
			if spec.has("max"):
				arg["max"] = spec["max"]
			if spec.has("uniform"):
				arg["uniform"] = spec["uniform"]
			if choices != null:
				arg["choices"] = choices
			args.append(arg)
	_ops[ns + "." + fn] = {"name": fn, "args": args}

	# effect aliases (deprecation: hidden + deprecatedBy) ------------------
	if def.get("hidden") and def.has("deprecatedBy"):
		_effect_aliases[ns + "." + fn] = def["deprecatedBy"]

	# param aliases (deprecation: paramAliases) ----------------------------
	if def.get("paramAliases") is Dictionary:
		_param_aliases[ns + "." + fn] = def["paramAliases"]

	# starter set (pass-rule; ns.func only — mirrors export-graph) ---------
	if _is_starter_def(registered):
		_starter_ops[ns + "." + fn] = true

	# define-map: globals carrying `define` -> {globalKey: DEFINE_NAME} (orchestrator promotion)
	if globals is Dictionary:
		var defs := {}
		for key in globals:
			var spec = globals[key]
			if spec is Dictionary and spec.get("define"):
				defs[key] = spec["define"]
		if not defs.is_empty():
			_define_map[ns + "." + fn] = defs

static func validate_definition_fields(def: Dictionary) -> String:
	var ver_err := validate_definition_version(def)
	if not ver_err.is_empty():
		return ver_err
	if def.has("starter") and typeof(def["starter"]) != TYPE_BOOL:
		return "starter must be boolean"
	if def.has("loopLevel"):
		var ll = def["loopLevel"]
		if not (ll is String) or not LOOP_LEVELS.has(ll):
			return "loopLevel must be 'noise' or 'exact'"
	if not def.has("tiling"):
		if def.has("tilingReason"):
			return "tilingReason requires tiling: \"none\""
		if def.has("samplingRadius"):
			return "samplingRadius requires a tiling declaration"
	else:
		var tiling = def["tiling"]
		if not (tiling is String) or not TILING_MODES.has(tiling):
			return "tiling must be exact, overlap, or none"
		if tiling == "exact":
			if def.has("tilingReason"):
				return "tilingReason is only allowed when tiling is \"none\""
			if def.has("samplingRadius") and (not _is_finite_num(def["samplingRadius"]) or float(def["samplingRadius"]) != 0.0):
				return "samplingRadius must be 0 or omitted when tiling is \"exact\""
		elif tiling == "overlap":
			if def.has("tilingReason"):
				return "tilingReason is only allowed when tiling is \"none\""
			if not def.has("samplingRadius"):
				return "samplingRadius is required when tiling is \"overlap\""
			var sr = def["samplingRadius"]
			if _is_finite_num(sr):
				if float(sr) < 0.0:
					return "samplingRadius must be non-negative"
			elif not (sr is Dictionary) or sr.is_empty():
				return "samplingRadius must be a non-negative number or object"
		elif tiling == "none":
			var tr = def.get("tilingReason")
			if not (tr is String) or tr.strip_edges().is_empty():
				return "tilingReason must be a non-empty string when tiling is \"none\""
			if def.has("samplingRadius"):
				return "samplingRadius must be omitted when tiling is \"none\""
	if def.has("cooperatingGroups"):
		var groups = def["cooperatingGroups"]
		if not (groups is Array):
			return "cooperatingGroups must be an array"
		for entry in groups:
			if not (entry is Dictionary):
				return "cooperatingGroups entry must be an object"
			if not (entry.get("group") is String) or str(entry["group"]).strip_edges().is_empty():
				return "cooperatingGroups.group must be a non-empty string"
			if not (entry.get("role") is String) or not COOPERATING_GROUP_ROLES.has(entry["role"]):
				return "invalid cooperatingGroups.role"
			var res = entry.get("resources")
			if not (res is Dictionary) or res.is_empty():
				return "cooperatingGroups.resources must be a nonempty object"
			for rk in res:
				if not (rk is String) or not rk.begins_with("global_"):
					return "cooperatingGroups resource must start with global_"
				if not (res[rk] is String) or not COOPERATING_RESOURCE_ROLES.has(res[rk]):
					return "invalid cooperatingGroups resource role"
	if def.has("includes"):
		var inc_errs := NMHash.validate_declared_includes(def["includes"])
		if not inc_errs.is_empty():
			return str(inc_errs[0])
	if def.has("passes"):
		var raw_passes = def.get("passes")
		if def.has("format") and raw_passes is Dictionary:
			if raw_passes.is_empty():
				return "passes must be nonempty"
			for pk in raw_passes:
				if not (pk is String) or not _is_valid_identifier(pk):
					return "pass key must be a DSL identifier"
				var pb = raw_passes[pk]
				if not (pb is Dictionary):
					return "pass must be an object"
				if pb.has("name") and str(pb["name"]) != pk:
					return "pass name must equal its key"
		elif raw_passes is Dictionary:
			return "named passes require format \"%s\" and version %d" % [PORTABLE_FORMAT, PORTABLE_VERSION]
	if def.has("globals"):
		var gl = def["globals"]
		if not (gl is Dictionary):
			return "globals must be an object"
		for gk in gl:
			var spec = gl[gk]
			if not (spec is Dictionary):
				return "global spec must be an object"
			if spec.has("inheritsSeed") and (typeof(spec["inheritsSeed"]) != TYPE_BOOL or spec["inheritsSeed"] != true):
				return "globals.%s.inheritsSeed must be true when present" % str(gk)
			if spec.has("unset"):
				if not INPUT_TEXTURE_TYPES.has(str(spec.get("type", ""))):
					return "globals.%s.unset is only valid on surface/volume/geometry" % str(gk)
				if not (spec["unset"] is String) or not UNSET_BEHAVIORS.has(spec["unset"]):
					return "globals.%s.unset must be chain, black, own, or named" % str(gk)
			if spec.has("displayOrder") and (typeof(spec["displayOrder"]) == TYPE_BOOL or not _is_finite_num(spec["displayOrder"])):
				return "globals.%s.displayOrder must be a finite number" % str(gk)
	return ""

# An effect is a starter iff no pass consumes an upstream-surface input (export-graph rule).
func _is_starter_def(def: Dictionary) -> bool:
	var passes = def.get("passes", [])
	if not (passes is Array):
		return true
	for p in passes:
		if p is Dictionary and p.get("inputs") is Dictionary:
			for v in p["inputs"].values():
				if _STARTER_INPUT_SENTINELS.has(v):
					return false
	return true

# ---------------------------------------------- renderer/canvas.js sanitizeEnumName (verbatim port)

static func _is_alpha(c: String) -> bool:
	return (c >= "a" and c <= "z") or (c >= "A" and c <= "Z")

static func _is_digit(c: String) -> bool:
	return c >= "0" and c <= "9"

static func _is_ws(c: String) -> bool:
	return c == " " or c == "\t" or c == "\n" or c == "\r"

static func _is_valid_identifier(name: String) -> bool:
	# reference: /^[a-zA-Z_][a-zA-Z0-9_]*$/
	if name.is_empty():
		return false
	if not (_is_alpha(name[0]) or name[0] == "_"):
		return false
	for i in range(1, name.length()):
		var c := name[i]
		if not (_is_alpha(c) or _is_digit(c) or c == "_"):
			return false
	return true

# "Cell Scale" -> "CellScale": uppercase the char after each whitespace run, drop the spaces, strip
# remaining non-identifier chars; "" if the result is not a valid identifier (reference returns null).
static func sanitize_enum_name(name: String) -> String:
	var result := ""
	var i := 0
	var n := name.length()
	while i < n:
		if _is_ws(name[i]):
			while i < n and _is_ws(name[i]):
				i += 1
			if i < n:
				result += name[i].to_upper()
				i += 1
		else:
			result += name[i]
			i += 1
	var stripped := ""
	for k in range(result.length()):
		var ch := result[k]
		if _is_alpha(ch) or _is_digit(ch) or ch == "_":
			stripped += ch
	return stripped if _is_valid_identifier(stripped) else ""
