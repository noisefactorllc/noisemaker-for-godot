# validator.gd — semantic validator for the Polymorphic DSL. Port of the REFERENCE
# shaders/src/lang/validator.js (cross-checked vs noisemaker-for-unity Validator.cs). Sources: upstream
# noisemaker + noisemaker-for-unity ONLY.
#
# validate(ast) -> {plans, diagnostics, render, vars, searchNamespaces, trailingComments?}. It
# flattens each chain statement into a list of steps with temp surfaces, resolves every argument
# against its op-spec (numeric/enum/vec/bool/color/surface/...), and collects diagnostics (it never
# throws except on a missing search directive — which the parser already guarantees).
#
# Instance-owned: constructed with an EffectRegistry, which supplies the ops table, the enum trees
# (project + std), the param/effect alias maps, and the starter set.
#
# GDScript adaptations vs the JS:
#   - Diagnostics are COLLECTED, not thrown. The record shape matches the reference exactly:
#     {code, message, severity, [location:{line}], [identifier]} (nodeId is always undefined in the
#     corpus and so omitted; the parser stores loc.col not loc.column, so location is line-only).
#   - `new Function(...)` (arrow-expression compilation) has no GDScript equivalent; Func args/
#     conditions produce the same JSON-serializable residue the reference does ({min,max} / {}) — the
#     live `fn` is dropped by JSON.stringify on both sides anyway, and the corpus produces no Func
#     value-args. Runtime func evaluation is a task for the live-wiring stage.
#   - `?.`/`??` -> .get()/guards; spreads -> Dictionary.duplicate(); JSON-clone -> duplicate(true).
extends RefCounted

# !! Do not expand — strict allowlist for string params (reference ALLOWED_STRING_PARAMS).
const ALLOWED_STRING_PARAMS := [
	"text.text", "text.font", "text.justify", "text.style",
	"midi.name", "midi.id", "audio.name", "audio.id",
]
const STATE_SURFACES := ["time", "frame", "mouse", "resolution", "seed", "a"]
const ALIAS_EOL_DATE := "2028-06-01"
const STATE_VALUES := ["time", "frame", "mouse", "resolution", "seed", "a", "u1", "u2", "u3", "u4", "s1", "s2", "b1", "b2", "a1", "a2", "deltaTime"]
const SURFACE_PASSTHROUGH_CALLS := ["read"]
const AUTOMATION_FIELDS := {
	"Oscillator": ["oscType", "min", "max", "speed", "offset", "seed"],
	"Midi": ["channel", "mode", "min", "max", "sensitivity", "name", "id", "cc", "nrpn", "zone", "members"],
	"Audio": ["band", "min", "max", "channel", "name", "id"],
}

# Reference descriptorEnums.js descriptorEnumFields: the enum-typed descriptor fields.
const DESCRIPTOR_ENUM_FIELDS := {
	"Oscillator": {"oscType": "oscKind"},
	"Midi": {"mode": "midiMode", "zone": "midiZone"},
	"Audio": {"band": "audioBand"},
}
const MAX_AUTOMATION_DEPTH := 8

const Diagnostics := preload("res://addons/noisemaker/compiler/lang/diagnostics.gd")
const DiscreteInt := preload("res://addons/noisemaker/compiler/lang/discrete_int.gd")
const EnumPaths := preload("res://addons/noisemaker/compiler/lang/enum_paths.gd")
const ShadersPragma := preload("res://addons/noisemaker/compiler/lang/shaders_pragma.gd")
const Migration := preload("res://addons/noisemaker/compiler/lang/migration.gd")

var reg                          # EffectRegistry
var _diagnostics: Array
var _temp_index: int
var _program_search_order: Array
var _symbols: Dictionary
var _enums_project: Dictionary   # effect-choice enum tree (reg.enums.project())
var _enums_std: Dictionary       # standard enum tree (reg.enums.std())
var _reported_automation_cycles: Dictionary
var _top_level_vars: Array       # ast.vars, declared in statement order
var _next_var: int               # index of the first not-yet-declared let
var _pending_lets: Dictionary    # names of the lets that come after the current statement
var _reads_before_let: Dictionary  # Ident positions that already have their read-before-let S003
var _program_shaders = null        # shaders pragma metadata if present on AST
# Element identity (reference validator.js): occurrence names are counted per effect name in
# source order; key names come from the naming body (the authored _id: values, the ids already
# claimed, and the other key names given so far).
var _occurrence_counts: Dictionary
var _naming_authored: Dictionary
var _naming_claimed: Dictionary
var _naming_given: Dictionary
var _let_call_positions: Dictionary  # "line:col" of every call written in a let
var _let_declarations: Dictionary    # "<keyScope>|<name>|<kind>" -> declarations in that scope
var _reported_let_names: Dictionary
var _let_names: Dictionary         # "<letScope>/<letKey>" -> the names the let gives its elements
var _key_scope: Array               # if branches add "if_<n>/b<k>"
var _if_count: int
# The program camera (reference validator.js declareCameraStatement): the first camera statement,
# with its let names resolved, and every camera declaration for the one-camera check.
var _camera_statement = null
var _camera_declarations: Array
var _program_camera_statements: Array
var _next_camera: int

var _element_id_records: Array = []  # [{"args": Dictionary, "id": String, "at": Dictionary, "scope": String}]

func _init(registry) -> void:
	reg = registry

# ---------------------------------------------------------------- entry

func validate(ast: Dictionary) -> Dictionary:
	_diagnostics = []
	_temp_index = 0
	_symbols = {}
	_reported_automation_cycles = {}
	_top_level_vars = (ast["vars"] if ast.get("vars") is Array else [])
	_next_var = 0
	_pending_lets = {}
	_reads_before_let = {}
	_element_id_records = []
	_program_shaders = ast.get("shaders")
	_occurrence_counts = {}
	_naming_authored = {}
	_authored_ids([ast.get("plans", []), ast.get("vars", [])], _naming_authored)
	_naming_claimed = {}
	_naming_given = {}
	_let_call_positions = {}
	_let_declarations = {}
	_reported_let_names = {}
	_let_names = {}
	_key_scope = []
	_if_count = 0
	_camera_statement = null
	_camera_declarations = []
	_program_camera_statements = ast.get("cameraStatements", []) if ast.get("cameraStatements") is Array else []
	_next_camera = 0
	_enums_project = reg.enums.project()
	_enums_std = reg.enums.std()

	var render = null
	if ast.get("render") != null:
		render = ast["render"].get("name")

	var ns_meta = ast.get("namespace")
	_program_search_order = ns_meta.get("searchOrder", []) if ns_meta is Dictionary else []
	if _program_search_order == null or _program_search_order.size() == 0:
		push_error("Missing required 'search' directive.")
		_program_search_order = []

	var plans: Array = []

	# Statements compile in order. Each one sees the lets written before it,
	# and the latest assignment of a name wins. Lets that come after the
	# last statement are still declared, so their own checks run.
	var statements: Array = (ast.get("plans", []) if ast.get("plans") is Array else [])
	var index := 0
	while index < statements.size():
		_declare_cameras_before(index)
		_declare_vars_before(index)
		var compiled = _compile_stmt(statements[index])
		if compiled != null:
			plans.push_back(compiled)
		index += 1
	_declare_cameras_before(9223372036854775807)
	_declare_vars_before(9223372036854775807)
	# One camera per program: a second declaration is an error where it is written.
	if _camera_declarations.size() > 1:
		var first = _camera_declarations[0]
		var first_loc = first.get("loc")
		var where := ""
		if first_loc is Dictionary:
			where = " (line %s, column %s)" % [_js_value_string(first_loc.get("line")), _js_value_string(first_loc.get("col", first_loc.get("column")))]
		for i in range(1, _camera_declarations.size()):
			_push_diag("S001", _camera_declarations[i], "A program has one camera: this camera() is a second declaration; the first is earlier" + where)
	_check_duplicate_element_ids(plans)
	_drop_marks(plans)

	var result := {
		"plans": plans,
		"diagnostics": _diagnostics,
		"render": render,
		"vars": (ast.get("vars", []) if ast.get("vars") is Array else []),
		"searchNamespaces": _program_search_order,
	}
	if ast.get("seed") is Dictionary:
		result["seed"] = ast["seed"].get("value")
	if ast.get("gamut") is Dictionary:
		result["gamut"] = ast["gamut"].get("value")
	if _program_shaders != null:
		result["shaders"] = _program_shaders
	if ast.get("migration") is Dictionary:
		result["migration"] = ast["migration"].get("value")
	# Compile state for the program camera; the dumps strip it (the reference keeps it
	# non-enumerable).
	if _camera_statement != null:
		result["cameraStatement"] = _camera_statement
	if ast.has("trailingComments"):
		result["trailingComments"] = ast["trailingComments"]
	return result

# ---------------------------------------------------------------- diagnostics

func _push_diag(code: String, node, message = null) -> void:
	# An identifier that already has its read-before-let S003 gets no further
	# diagnostics (matched by its source position; the reference matches the
	# node object, and one source position is one node).
	if node is Dictionary and node.has("position") and _reads_before_let.has(node["position"]):
		return
	if message == null:
		message = Diagnostics.default_message(code)
	var ident_name = _extract_identifier_name(node)
	var enriched: String = message
	if ident_name != null and ident_name != "" and not message.contains(ident_name) and not message.contains("'"):
		enriched = "%s: '%s'" % [message, ident_name]
	var rec := {
		"code": code,
		"message": enriched,
		"severity": Diagnostics.severity(code),
	}
	if node is Dictionary and node.get("loc") is Dictionary and node["loc"].has("line"):
		var loc: Dictionary = node["loc"]
		var location := {"line": loc["line"]}
		var col = loc["column"] if (loc.has("column") and loc["column"] != null) else (loc["col"] if loc.has("col") else null)
		if col != null:
			location["column"] = col
		rec["location"] = location
	if ident_name != null and ident_name != "":
		rec["identifier"] = ident_name
	_diagnostics.push_back(rec)

func _extract_identifier_name(node):
	if node == null or not (node is Dictionary):
		return null
	var t = node.get("type")
	if t == "Ident":
		return node.get("name")
	if t == "Member" and node.get("path") is Array:
		return ".".join(node["path"])
	if t == "Call":
		return node.get("name")
	if t == "Func" and node.get("src"):
		var src: String = node["src"]
		return "{%s%s}" % [src.substr(0, 30), ("..." if src.length() > 30 else "")]
	if node.get("name"):
		return node.get("name")
	var node_value = node.get("value")
	if node_value is float and is_nan(node_value):
		return "[%s]" % [node.get("type") if node.get("type") != null else "unknown"]
	if node_value:
		return _js_value_string(node_value)
	return "[%s]" % [node.get("type") if node.get("type") != null else "unknown"]

# Top-level lets are declared in statement order (see validate). `_pending_lets`
# holds the names of the lets that come after the current statement.
func _declare_var_count(count: int) -> void:
	while _next_var < _top_level_vars.size() and _next_var < count:
		_declare_var(_top_level_vars[_next_var])
		_next_var += 1
	_pending_lets = {}
	for i in range(_next_var, _top_level_vars.size()):
		_pending_lets[_top_level_vars[i]["name"]] = true

# The program's camera statements, each declared in statement order: after the lets written
# before it and before those written after it.
func _declare_cameras_before(plan_index: int) -> void:
	while _next_camera < _program_camera_statements.size() \
			and int(_program_camera_statements[_next_camera].get("planIndex", 0)) <= plan_index:
		var stmt: Dictionary = _program_camera_statements[_next_camera]
		_next_camera += 1
		_declare_var_count(int(stmt.get("varsBefore", 0)))
		_declare_camera_statement(stmt)

# A camera statement's let names resolve as an effect argument's do, array elements included.
func _declare_camera_statement(stmt: Dictionary) -> void:
	var call: Dictionary = stmt["chain"][0]
	_report_reads_before_let(stmt.get("chain"))
	var resolved = _substitute(_clone(call))
	if resolved is Dictionary and resolved.get("kwargs") is Dictionary:
		for key in resolved["kwargs"].keys():
			var value = resolved["kwargs"][key]
			if value is Dictionary and value.get("type") == "ArrayLiteral":
				var copy: Dictionary = value.duplicate()
				var elements: Array = []
				for element in (value.get("elements", []) if value.get("elements") is Array else []):
					elements.push_back(_substitute(element))
				copy["elements"] = elements
				resolved["kwargs"][key] = copy
	_camera_declarations.push_back(call)
	if _camera_statement == null:
		_camera_statement = {
			"call": resolved,
			"planIndex": stmt.get("planIndex", 0),
			"varsBefore": stmt.get("varsBefore", 0),
		}

static func _is_camera_statement(stmt) -> bool:
	if not (stmt is Dictionary):
		return false
	var chain = stmt.get("chain")
	return chain is Array and chain.size() == 1 and chain[0] is Dictionary \
		and chain[0].get("type") == "Call" and chain[0].get("name") == "camera" \
		and stmt.get("write") == null and stmt.get("write3d") == null

func _declare_vars_before(plan_index: int) -> void:
	while _next_var < _top_level_vars.size() and int(_top_level_vars[_next_var].get("planIndex", 0)) <= plan_index:
		_declare_var(_top_level_vars[_next_var])
		_next_var += 1
	_pending_lets = {}
	for i in range(_next_var, _top_level_vars.size()):
		_pending_lets[_top_level_vars[i]["name"]] = true

# A statement that reads a variable before any let assigns it gets S003
# "Variable used before assignment" at the identifier. Other diagnostics for
# that identifier node are not added.
func _report_reads_before_let(node) -> void:
	if _pending_lets.is_empty():
		return
	if node is Array:
		for item in node:
			_report_reads_before_let(item)
		return
	if node == null or not (node is Dictionary):
		return
	if node.get("type") is String and node["type"] == "Ident" and _pending_lets.has(node.get("name")) \
			and not _symbols.has(node.get("name")):
		if not _reads_before_let.has(node.get("position")):
			var position = node.get("position")
			if position is Dictionary:
				_push_diag("S003", {"type": "Ident", "name": node["name"], "loc": {"line": position["line"], "column": position["column"]}})
			else:
				_push_diag("S003", {"type": "Ident", "name": node["name"]})
			_reads_before_let[node.get("position")] = true
		return
	for value in node.values():
		_report_reads_before_let(value)

# ---------------------------------------------------------------- helpers

func _clamp(value, mn, mx):
	if (mn is float or mn is int) and value < mn:
		return mn
	if (mx is float or mx is int) and value > mx:
		return mx
	return value

func _js_value_string(value) -> String:
	if value == null:
		return "undefined"
	if value is float:
		if is_nan(value):
			return "NaN"
		if is_inf(value):
			return "Infinity" if value > 0 else "-Infinity"
		if value == floor(value):
			return str(int(value))
	return str(value)

func _to_boolean(value) -> bool:
	if value is float or value is int:
		return value != 0
	return bool(value)

func _to_surface(arg):
	if arg == null or not (arg is Dictionary):
		return null
	var t = arg.get("type")
	if t == "OutputRef":
		return {"kind": "output", "name": arg.get("name")}
	if t == "SourceRef":
		return {"kind": "source", "name": arg.get("name")}
	if t == "XyzRef":
		return {"kind": "xyz", "name": arg.get("name")}
	if t == "VelRef":
		return {"kind": "vel", "name": arg.get("name")}
	if t == "RgbaRef":
		return {"kind": "rgba", "name": arg.get("name")}
	if t == "MeshRef":
		return {"kind": "mesh", "name": arg.get("name")}
	if t == "Ident" and arg.get("name") == "none":
		return {"kind": "output", "name": "none"}
	if t == "Ident" and STATE_SURFACES.has(arg.get("name")):
		return {"kind": "state", "name": arg.get("name")}
	return null

func _call_to_surface(node):
	if node == null or not (node is Dictionary):
		return null
	if node.get("type") == "Chain" and node.get("chain") is Array and node["chain"].size() == 1:
		return _call_to_surface(node["chain"][0])
	if node.get("type") != "Call" or not SURFACE_PASSTHROUGH_CALLS.has(node.get("name")):
		return null
	var target = null
	if node.get("args") is Array and node["args"].size():
		target = node["args"][0]
	if target == null and node.get("kwargs") is Dictionary:
		target = node["kwargs"].get("tex")
	if target == null:
		return null
	return _to_surface(target)

func _is_starter_op(name) -> bool:
	if not (name is String):
		return false
	if name == "particles" or name == "render.particles":
		return false
	var starters: Dictionary = reg.starter_ops()
	if starters.has(name):
		return true
	var parts = name.split(".")
	if parts.size() > 1:
		var canonical: String = parts[parts.size() - 1]
		if starters.has(canonical):
			for op in starters:
				if op.ends_with("." + canonical):
					return false
			return true
	return false

func _check_effect_alias(op_name):
	var new_name = reg.effect_aliases().get(op_name)
	if new_name == null:
		return null
	var old_name: String = op_name.split(".")[-1] if op_name.contains(".") else op_name
	return "effect '%s' is deprecated, use '%s' instead." % [old_name, new_name]

func _clone(node):
	if node is Dictionary or node is Array:
		return node.duplicate(true)
	return node

# Resolve a dotted enum path to a number/leaf (symbols, then project enums, then std enums).
func _resolve_enum(path):
	if not (path is Array) or path.size() == 0:
		return null
	var head = path[0]
	var rest = path.slice(1)
	var cur
	if _symbols.has(head):
		cur = _symbols[head]
		if cur is Dictionary and (cur.get("type") == "Number" or cur.get("type") == "Boolean"):
			cur = cur.get("value")
	elif _enums_project.has(head):
		cur = _enums_project[head]
	elif _enums_std.has(head):
		cur = _enums_std[head]
	else:
		return null
	for part in rest:
		if cur is Dictionary and cur.has(part):
			cur = cur[part]
		else:
			return null
	if cur is Dictionary and (cur.get("type") == "Number" or cur.get("type") == "Boolean"):
		return cur.get("value")
	return cur

func _can_resolve_op_name(name) -> bool:
	for ns in _program_search_order:
		if reg.get_op("%s.%s" % [ns, name]) != null:
			return true
	return false

func _resolve_call(call: Dictionary) -> Dictionary:
	var cname = call.get("name")
	if _symbols.has(cname):
		var val = _symbols[cname]
		if val is Dictionary and val.get("type") == "Ident":
			var merged := call.duplicate()
			merged["name"] = val.get("name")
			return merged
		if val is Dictionary and val.get("type") == "Call":
			var merged_args: Array = (val.get("args").duplicate() if val.get("args") is Array else [])
			var call_args: Array = (call.get("args") if call.get("args") is Array else [])
			for i in range(call_args.size()):
				merged_args.push_back(call_args[i])
			var merged_kw = null
			if val.get("kwargs") is Dictionary:
				merged_kw = val["kwargs"].duplicate()
			if call.get("kwargs") is Dictionary:
				if merged_kw == null:
					merged_kw = {}
				for k in call["kwargs"].keys():
					merged_kw[k] = call["kwargs"][k]
			var merged := {"type": "Call", "name": val.get("name"), "args": merged_args}
			var loc = call.get("loc", val.get("loc"))
			if loc != null:
				merged["loc"] = loc
			if merged_kw != null:
				merged["kwargs"] = merged_kw
				if not merged_args.is_empty():
					var has_bound_keyword := false
					for key in val.get("kwargs", {}):
						if key != "_skip" and key != "_id":
							has_bound_keyword = true
					var color_limit: int = merged_args.size()
					if has_bound_keyword:
						color_limit = val.get("positionalsByIndex", {}).get("colorSplatLimit", val.get("args", []).size())
					merged["positionalsByIndex"] = {"colorSplatLimit": color_limit}
			if call.get("namespace") != null:
				merged["namespace"] = call["namespace"].duplicate()
			elif val.get("namespace") != null:
				merged["namespace"] = val["namespace"].duplicate()
			return merged
	return call

func _first_chain_call(node):
	if node == null or not (node is Dictionary):
		return null
	if node.get("type") == "Call":
		return node
	if node.get("type") == "Chain":
		var head = node["chain"][0] if (node.get("chain") is Array and node["chain"].size()) else null
		return head if (head is Dictionary and head.get("type") == "Call") else null
	return null

func _get_starter_info(node):
	if node == null or not (node is Dictionary):
		return null
	if node.get("type") == "Call":
		var name = node.get("name")
		if node.get("namespace") is Dictionary and node["namespace"].get("resolved"):
			name = "%s.%s" % [node["namespace"]["resolved"], node["name"]]
		return {"call": node, "index": 0} if _is_starter_op(name) else null
	if node.get("type") == "Chain" and node.get("chain") is Array:
		for i in range(node["chain"].size()):
			var entry = node["chain"][i]
			if entry is Dictionary and entry.get("type") == "Call":
				var name = entry.get("name")
				if entry.get("namespace") is Dictionary and entry["namespace"].get("resolved"):
					name = "%s.%s" % [entry["namespace"]["resolved"], entry["name"]]
				if _is_starter_op(name):
					return {"call": entry, "index": i}
	return null

func _is_starter_chain(node) -> bool:
	if node == null or not (node is Dictionary) or node.get("type") != "Chain":
		return false
	var starter = _get_starter_info(node)
	return starter != null and starter.get("index") == 0

func _substitute(node, resolving: Array = []):
	if node == null:
		return node
	if not (node is Dictionary):
		return node
	var t = node.get("type")
	if t == "Ident" and resolving.has(node.get("name")):
		var cycle_start := resolving.find(node["name"])
		var cycle: Array = resolving.slice(cycle_start)
		cycle.push_back(node["name"])
		var cycle_key := " -> ".join(cycle)
		if not _reported_automation_cycles.has(cycle_key):
			_reported_automation_cycles[cycle_key] = true
			_push_diag("S001", node, "Automation cycle detected: %s" % cycle_key)
		return {"type": "Number", "value": 0, "_automationInvalid": true}
	if t == "Ident" and _symbols.has(node.get("name")):
		var next_resolving := resolving.duplicate()
		next_resolving.push_back(node["name"])
		var result = _substitute(_clone(_symbols[node["name"]]), next_resolving)
		if result is Dictionary:
			result["_varRef"] = node["name"]
		return result
	if AUTOMATION_FIELDS.has(t):
		var mapped: Dictionary = node.duplicate()
		var enum_fields: Dictionary = DESCRIPTOR_ENUM_FIELDS.get(t, {})
		for field in AUTOMATION_FIELDS[t]:
			if node.has(field):
				var value = node[field]
				if enum_fields.has(field) and value is Dictionary and value.get("type") == "Ident" \
						and _is_own_choice({"enum": enum_fields[field]}, value.get("name")):
					mapped[field] = value
				else:
					mapped[field] = _substitute(value, resolving)
		return mapped
	if t == "Chain":
		var mapped: Array = []
		for c in node["chain"]:
			mapped.push_back(_substitute(c, resolving))
		return {"type": "Chain", "chain": mapped}
	if t == "Call":
		var mapped_args: Array = []
		for a in node.get("args", []):
			mapped_args.push_back(_substitute(a, resolving))
		var mapped_call := {"type": "Call", "name": node.get("name"), "args": mapped_args}
		if node.has("loc"):
			mapped_call["loc"] = node["loc"]
		if node.has("positionalsByIndex"):
			mapped_call["positionalsByIndex"] = node["positionalsByIndex"]
		if node.get("kwargs") is Dictionary:
			var kw := {}
			for k in node["kwargs"].keys():
				kw[k] = _substitute(node["kwargs"][k], resolving)
			mapped_call["kwargs"] = kw
		return _resolve_call(mapped_call)
	return node

func _declare_var(v: Dictionary) -> void:
	_record_let_calls(v.get("expr"))
	var expr = _substitute(_clone(v.get("expr")), [v.get("name")])
	if expr is Dictionary and (expr.get("type") == "Chain" or expr.get("type") == "Call") \
			and not (expr.get("type") == "Call" and str(expr.get("name")) in ["vec2", "vec3", "vec4"]):
		# The elements written in a let are counted here, once, and not where the let is used.
		_mark_let_elements(expr, {"_letKey": _let_key_of(v, "effect"), "_letScope": "/".join(_key_scope), "_letBody": ""})
	if expr is Dictionary and _is_starter_chain(expr):
		var head = _first_chain_call(expr)
		if head:
			_push_diag("S006", head)
	if expr == null or (expr is Dictionary and expr.get("type") == "Ident" and (expr.get("name") == "null" or expr.get("name") == "undefined")):
		_push_diag("S004", v)
		return
	if expr is Dictionary and expr.get("type") == "Ident" and not _symbols.has(expr.get("name")) and not STATE_VALUES.has(expr.get("name")) and reg.get_op(expr.get("name")) == null and not _can_resolve_op_name(expr.get("name")):
		_push_diag("S003", expr)
		return
	if expr is Dictionary and expr.get("type") == "Chain" and expr["chain"].size() == 1:
		_symbols[v["name"]] = expr["chain"][0]
	elif expr is Dictionary and expr.get("type") == "Member":
		var resolved = _resolve_enum(expr["path"])
		if resolved is float or resolved is int:
			_symbols[v["name"]] = {"type": "Number", "value": resolved}
		elif resolved != null:
			_symbols[v["name"]] = resolved
		else:
			_symbols[v["name"]] = expr
	else:
		_symbols[v["name"]] = expr

func _eval_expr(node):
	var expr = _substitute(_clone(node))
	if expr is Dictionary and _is_starter_chain(expr):
		var head = _first_chain_call(expr)
		if head:
			_push_diag("S006", head)
	if expr is Dictionary and expr.get("type") == "Member":
		var resolved = _resolve_enum(expr["path"])
		if resolved is float or resolved is int:
			return {"type": "Number", "value": resolved}
		if resolved != null:
			return resolved
	return expr

# Conditions compile arrow-expressions to runtime closures in the reference; here we produce the
# same serializable residue (a Func condition serializes to {} — the live fn is dropped by JSON).
func _eval_condition(node):
	var expr = _eval_expr(node)
	if expr == null:
		return false
	if not (expr is Dictionary):
		return false
	var t = expr.get("type")
	if t == "Number":
		return _to_boolean(expr.get("value"))
	if t == "Boolean":
		return bool(expr.get("value"))
	if t == "Func":
		return {}  # live fn(state) dropped by JSON.stringify; corpus has none
	if t == "Ident":
		if _symbols.has(expr.get("name")):
			return _eval_condition(_symbols[expr["name"]])
		if STATE_VALUES.has(expr.get("name")):
			return {}  # {fn:(state)=>...} -> {} after JSON
		_push_diag("S003", expr)
		return false
	if t == "Member":
		var cur = _resolve_enum(expr["path"])
		if cur is float or cur is int:
			return _to_boolean(cur)
		if cur != null:
			return _to_boolean(cur)
		_push_diag("S001", expr, "Unknown enum path: '%s'" % [".".join(expr["path"]) if expr.get("path") is Array else "unknown"])
		return false
	return false

func _build_namespace_snapshot(call_namespace):
	if call_namespace == null or not (call_namespace is Dictionary):
		return null
	var snap := {
		"call": {
			"name": call_namespace.get("name") if call_namespace.get("name") is String else null,
			"resolved": call_namespace.get("resolved") if call_namespace.get("resolved") is String else null,
			"explicit": bool(call_namespace.get("explicit")),
			"source": call_namespace.get("source") if call_namespace.get("source") is String else null,
		}
	}
	if call_namespace.get("searchOrder") is Array:
		snap["call"]["searchOrder"] = call_namespace["searchOrder"].duplicate()
	if call_namespace.get("fromOverride"):
		snap["call"]["fromOverride"] = true
	if call_namespace.get("resolved"):
		snap["resolved"] = call_namespace["resolved"]
	return snap

# ---------------------------------------------------------------- statement compilation

func _compile_stmt(stmt):
	if not (stmt is Dictionary):
		return null
	if _is_camera_statement(stmt):
		# Statements inside a block or a branch reach here.
		_push_diag("S001", stmt["chain"][0], "camera() is a program statement: write it in the program body, not inside a block")
		return null
	var t = stmt.get("type")
	if t == "IfStmt":
		_if_count += 1
		var if_key := "if_%d" % _if_count
		_report_reads_before_let(stmt.get("condition"))
		var cond = _eval_condition(stmt.get("condition"))
		var then_branch = _compile_branch(if_key, 0, stmt.get("then"))
		var elif_list: Array = []
		var branch := 0
		for e in (stmt.get("elif", []) if stmt.get("elif") is Array else []):
			branch += 1
			_report_reads_before_let(e.get("condition"))
			var e_cond = _eval_condition(e.get("condition"))
			elif_list.push_back({"cond": e_cond, "then": _compile_branch(if_key, branch, e.get("then"))})
		var else_branch = _compile_branch(if_key, branch + 1, stmt.get("else"))
		return {"type": "Branch", "cond": cond, "then": then_branch, "elif": elif_list, "else": else_branch}
	if t == "Break":
		return {"type": "Break"}
	if t == "Continue":
		return {"type": "Continue"}
	if t == "Return":
		var node := {"type": "Return"}
		if stmt.get("value") != null:
			_report_reads_before_let(stmt["value"])
			node["value"] = _eval_expr(stmt["value"])
		return node
	return _compile_chain_statement(stmt)

# One branch of an `if`, compiled under its key scope.
func _compile_branch(if_key: String, k: int, body) -> Array:
	_key_scope.push_back("%s/b%d" % [if_key, k])
	var compiled := _compile_block(body)
	_key_scope.pop_back()
	return compiled

func _compile_block(body) -> Array:
	var result: Array = []
	# A `let` inside a block applies to the rest of that block only, so a
	# block cannot change how statements outside it compile.
	var shadowed: Dictionary = {}
	for s in (body if body is Array else []):
		if s is Dictionary and s.get("type") == "VarAssign":
			if not shadowed.has(s.get("name")):
				shadowed[s["name"]] = {"value": _symbols[s["name"]]} if _symbols.has(s["name"]) else null
			_declare_var(s)
			# Kept as the parser node, like the top-level `vars` entries.
			result.push_back(s)
			continue
		var compiled = _compile_stmt(s)
		if compiled != null:
			result.push_back(compiled)
	for name in shadowed:
		var previous = shadowed[name]
		if previous != null:
			_symbols[name] = previous["value"]
		else:
			_symbols.erase(name)
	return result

func _compile_chain_statement(stmt: Dictionary):
	var chain: Array = []
	var states: Array = []

	_report_reads_before_let(stmt.get("chain"))
	var chain_node := {"type": "Chain", "chain": stmt.get("chain")}
	var has_write = stmt.get("write") != null or stmt.get("write3d") != null
	if not has_write and _is_starter_chain(chain_node):
		_push_diag("S006", stmt["chain"][0])
	if not has_write:
		_push_diag("S001", stmt["chain"][0], "Chain must have explicit write() or write3d() target")
		return null

	var write_name = stmt["write"].get("name") if stmt.get("write") is Dictionary else null
	var write3d_target = null
	if stmt.get("write3d") is Dictionary:
		var w3 = stmt["write3d"]
		write3d_target = {
			"tex3d": {"kind": "vol", "name": (w3["tex3d"].get("name") if w3.get("tex3d") is Dictionary else w3.get("tex3d"))},
			"geo": {"kind": "geo", "name": (w3["geo"].get("name") if w3.get("geo") is Dictionary else w3.get("geo"))},
		}

	var final_index = _process_chain(stmt.get("chain"), null, chain, states, write_name, false)

	var write_surf = null
	if stmt.get("write") is Dictionary:
		write_surf = {"kind": "output", "name": stmt["write"].get("name")}
	var plan := {"chain": chain, "write": write_surf, "write3d": write3d_target, "final": final_index, "states": states}
	if stmt.has("leadingComments"):
		plan["leadingComments"] = stmt["leadingComments"]
	return plan

# ---------------------------------------------------------------- element identity
# Reference validator.js: authoredIds, opNameOf, validDrawOrigin, occurrenceOf, nextOccurrence,
# keyNameFor, recordLetCalls, markLetElements, markLetValue, nameLetElements, letKeyOf.

func _authored_ids(node, ids: Dictionary) -> void:
	if node is Array:
		for item in node:
			_authored_ids(item, ids)
		return
	if not (node is Dictionary):
		return
	if node.get("type") is String and node["type"] == "PartDecl":
		return
	var kw = node.get("kwargs")
	for id_node in [node.get("_id"), kw.get("_id") if kw is Dictionary else null]:
		if id_node is Dictionary and id_node.get("type") == "String" and id_node.get("value") is String \
				and _is_valid_element_id(id_node["value"]):
			ids[id_node["value"]] = true
	for value in node.values():
		_authored_ids(value, ids)

func _op_name_of(call: Dictionary):
	var candidates: Array = []
	var ns = call.get("namespace")
	if ns is Dictionary and ns.get("resolved"):
		candidates.push_back("%s.%s" % [ns["resolved"], call.get("name")])
	var search_order = ns.get("searchOrder") if ns is Dictionary else _program_search_order
	if search_order is Array:
		for n in search_order:
			candidates.push_back("%s.%s" % [n, call.get("name")])
	for candidate in candidates:
		if reg.get_op(candidate) != null:
			return candidate
	return null

# A migrated `_drawOp:` origin, when it is a literal string that names a recorded migration
# origin for the op.
func _valid_draw_origin(call: Dictionary, op):
	var kw = call.get("kwargs")
	var node = kw.get("_drawOp") if kw is Dictionary else null
	if not (node is Dictionary) or node.get("type") != "String" or node.has("_varRef") or not (node.get("value") is String):
		return null
	var origin := _decode_json_string_literal_content(node["value"])
	return origin if Migration.is_valid_draw_origin(origin, op) else null

# The name an element's occurrence is counted under: its op's first name (honoring a validated
# `_drawOp:` origin), or the name as written when no entry renames its op.
func _occurrence_of(call: Dictionary) -> String:
	var op = _op_name_of(call)
	var origin = _valid_draw_origin(call, op) if op != null else null
	var first = null
	if origin != null:
		first = Migration.draw_key_effect_name(origin)
	elif op != null:
		first = Migration.draw_key_effect_name(op)
	if first != null and first != op:
		return str(first).substr(str(first).rfind(".") + 1)
	return str(call.get("name"))

func _next_occurrence(effect_name: String) -> String:
	var n := int(_occurrence_counts.get(effect_name, 0)) + 1
	_occurrence_counts[effect_name] = n
	return "%s_%d" % [effect_name, n]

# An element's key name: its `_id:` if this is the first element of the body to claim it,
# otherwise its occurrence name, with `'` added while that name is an authored id or already given.
func _key_name_for(occurrence: String, id_node, at) -> String:
	if id_node is Dictionary and id_node.get("type") == "String" and id_node.get("value") is String \
			and _is_valid_element_id(id_node["value"]) and not _naming_claimed.has(id_node["value"]):
		_naming_claimed[id_node["value"]] = true
		return id_node["value"]
	var name := occurrence
	while _naming_authored.has(name) or _naming_given.has(name):
		name += "'"
	_naming_given[name] = true
	if name != occurrence:
		_push_diag("S014", at, "'%s' is another element's _id:, so this element draws as '%s'" % [occurrence, name])
	return name

func _source_position(loc) -> String:
	if not (loc is Dictionary):
		return ""
	return "%s:%s" % [loc.get("line"), loc.get("col")]

func _record_let_calls(node) -> void:
	if node is Array:
		for item in node:
			_record_let_calls(item)
		return
	if not (node is Dictionary):
		return
	if node.get("type") is String and node["type"] == "Call" and node.get("loc") is Dictionary:
		_let_call_positions[_source_position(node["loc"])] = true
	for value in node.values():
		_record_let_calls(value)

func _let_key_of(v: Dictionary, kind: String) -> String:
	var scope_key := "%s|%s|%s" % ["/".join(_key_scope), v.get("name"), kind]
	var k := int(_let_declarations.get(scope_key, 0)) + 1
	_let_declarations[scope_key] = k
	return "let:%s" % [v.get("name")] if k == 1 else "let:%s#%d" % [v.get("name"), k]

func _chain_calls(node) -> Array:
	var calls: Array = []
	if not (node is Dictionary):
		return calls
	var items: Array = node.get("chain", []) if node.get("type") == "Chain" else [node]
	for c in items:
		if c is Dictionary and c.get("type") == "Call" and c.get("name"):
			calls.push_back(c)
	return calls

func _is_effect_value(value) -> bool:
	if not (value is Dictionary) or (value.get("type") != "Chain" and value.get("type") != "Call"):
		return false
	if _call_to_surface(value) != null:
		return false
	var head = value
	if value.get("type") == "Chain":
		head = value["chain"][0] if value.get("chain") is Array and value["chain"].size() > 0 else null
	return head is Dictionary and head.get("type") == "Call" and head.get("name")

# The values of a call that the compiler builds as elements of their own: effects and chains
# bound to the call's surface parameters (bound as _resolve_args binds them).
func _effect_values_of(call: Dictionary) -> Array:
	var values: Array = []
	var op = _op_name_of(call)
	if op == null:
		return values
	var spec = reg.get_op(op)
	var spec_args: Array = spec.get("args", []) if spec is Dictionary and spec.get("args") is Array else []
	var kw = (call["kwargs"] as Dictionary).duplicate() if call.get("kwargs") is Dictionary else null
	if kw != null:
		_resolve_param_aliases(op, kw)
	var call_args = call.get("args", [])
	for i in range(spec_args.size()):
		var def = spec_args[i]
		if not (def is Dictionary) or def.get("type") != "surface":
			continue
		var dname = def.get("name")
		var node = kw[dname] if (kw != null and kw.has(dname)) else _arg(call_args, i)
		if _is_effect_value(node):
			values.push_back(node)
	return values

func _is_split_continuation_of(c: Dictionary, split_origins: Dictionary) -> bool:
	var op = _op_name_of(c)
	if op == null:
		return false
	var origin = _valid_draw_origin(c, op)
	return origin != null and not Migration.is_merge_or_rename_origin(origin, op) \
		and Migration.is_valid_split_origin(origin, op) and split_origins.has(origin)

func _record_merge_origin(c: Dictionary, split_origins: Dictionary) -> void:
	var op = _op_name_of(c)
	if op == null:
		return
	var origin = _valid_draw_origin(c, op)
	if origin != null and Migration.is_merge_or_rename_origin(origin, op):
		split_origins[origin] = true

# Count and mark the elements written in a let, in source order, on its substituted expression.
# An element that already carries a mark comes from another let, where it was counted.
func _mark_let_elements(node, marks: Dictionary) -> void:
	var own: Array = []
	var split_origins := {}
	for c in _chain_calls(node):
		if not c.has("_letKey"):
			if _is_split_continuation_of(c, split_origins):
				c.merge(marks, true)
			else:
				c.merge(marks, true)
				c["_letOccurrence"] = _next_occurrence(_occurrence_of(c))
				own.push_back(c)
				_record_merge_origin(c, split_origins)
		for value in _effect_values_of(c):
			_mark_let_value(value)
	_name_let_elements(own, marks)

func _mark_let_value(node) -> void:
	var split_origins := {}
	for c in _chain_calls(node):
		if c.get("_letCounted") != true and not c.has("_letKey"):
			c["_letCounted"] = true
			if not _is_split_continuation_of(c, split_origins):
				_next_occurrence(_occurrence_of(c))
				_record_merge_origin(c, split_origins)
		for value in _effect_values_of(c):
			_mark_let_value(value)

# Name the elements of a let's chain: an `_id:` written in the let, unless an earlier element of
# the let took it, else the element's occurrence name, with `'` added while that name is taken.
func _name_let_elements(own: Array, marks: Dictionary) -> void:
	var names := {}
	for c in own:
		var id_node = c.get("kwargs", {}).get("_id") if c.get("kwargs") is Dictionary else null
		if id_node is Dictionary and id_node.get("type") == "String" and not id_node.has("_varRef") \
				and id_node.get("value") is String and _is_valid_element_id(id_node["value"]) \
				and not names.has(id_node["value"]):
			c["_letName"] = id_node["value"]
			names[id_node["value"]] = true
	for c in own:
		if c.has("_letName"):
			continue
		var name: String = c["_letOccurrence"]
		while names.has(name):
			name += "'"
		if name != c["_letOccurrence"]:
			_report_let_name(c, name, "'%s' is another element's _id: in this let, so this element draws as '%s'" % [c["_letOccurrence"], name])
		c["_letName"] = name
		names[name] = true
	_let_names[_join_key([marks["_letScope"], marks["_letKey"]])] = names

static func _join_key(segments: Array) -> String:
	var kept: Array = []
	for segment in segments:
		if segment != null and str(segment) != "":
			kept.push_back(str(segment))
	return "/".join(kept)

# The key name of an element of a let's chain where the let is used: the let's own name for it,
# or an `_id:` written at the use, which claims the name (reference letKeyName).
func _let_key_name(call: Dictionary, id_node, at) -> String:
	var own := str(call.get("_letName", ""))
	if not (id_node is Dictionary) or id_node.get("type") != "String" or id_node.has("_varRef") \
			or not (id_node.get("value") is String) or not _is_valid_element_id(id_node["value"]) \
			or id_node.has("_letIdOrigin"):
		return own
	if _naming_claimed.has(id_node["value"]):
		return own
	_naming_claimed[id_node["value"]] = true
	var names: Dictionary = _let_names.get(_join_key([call.get("_letScope"), call.get("_letKey")]), {})
	var name: String = id_node["value"]
	while names.has(name):
		name += "'"
	if name != id_node["value"]:
		_report_let_name(at, name, "'%s' is the let's own name for an element, so this element draws as '%s'" % [id_node["value"], name])
	return name

# S014 for a let's name, once for each place.
func _report_let_name(at, name: String, message: String) -> void:
	if at is Dictionary and at.get("loc") is Dictionary:
		var report := "%s|%s" % [_source_position(at["loc"]), name]
		if _reported_let_names.has(report):
			return
		_reported_let_names[report] = true
	_push_diag("S014", at, message)

const LET_MARKS := ["_letKey", "_letScope", "_letBody", "_letOccurrence", "_letName", "_letCounted"]

# The let marks are compile state; the compiled plans carry none (reference dropMarks).
func _drop_marks(node) -> void:
	if node is Array:
		for item in node:
			_drop_marks(item)
		return
	if not (node is Dictionary):
		return
	# An argument named `type` holds a number or a node here; only a string names a node type.
	if node.get("type") is String and node["type"] == "Call":
		for mark in LET_MARKS:
			node.erase(mark)
	for value in node.values():
		_drop_marks(value)

func _keep_element_id(node, args: Dictionary) -> void:
	if node is Dictionary and node.get("type") == "String" and not node.has("_varRef") \
			and node.get("value") is String \
			and RegEx.create_from_string("^[A-Za-z][A-Za-z0-9_]*$").search(node["value"]) != null:
		args["_id"] = node["value"]

# The chain flattener. Returns the final temp index (or null). Appends steps to `chain`.
func _process_chain(calls, input, chain: Array, states: Array, write_name, allow_starterless: bool, split_origins = null):
	if split_origins == null:
		split_origins = {}
	var current = input
	for original in (calls if calls is Array else []):
		var ot = original.get("type") if original is Dictionary else null

		if ot == "Read":
			if current != null:
				_push_diag("S001", original, "read() is a starter node and cannot be chained inline. Use standalone read() to start a new chain.")
				continue
			var surface = _to_surface(original.get("surface"))
			if surface == null:
				_push_diag("S001", original, "read() requires a valid surface reference")
				continue
			var idx := _temp_index; _temp_index += 1
			var step_args := {"tex": surface}
			if original.get("_skip") == true:
				step_args["_skip"] = true
			_keep_element_id(original.get("_id"), step_args)
			var step := {"op": "_read", "args": step_args, "from": null, "temp": idx, "builtin": true}
			if original.has("leadingComments"):
				step["leadingComments"] = original["leadingComments"]
			chain.push_back(step)
			current = idx
			continue

		if ot == "Read3D" and original.get("geo") != null:
			if current != null:
				_push_diag("S001", original, "read3d() is a starter node and cannot be chained inline. Use standalone read3d() to start a new chain.")
				continue
			var tex3d = _ref3d(original.get("tex3d"), "vol", "tex3d")
			var geo = _ref3d(original.get("geo"), "geo", "geo")
			if tex3d == null or geo == null:
				_push_diag("S001", original, "read3d() as starter requires tex3d and geo references")
				continue
			var idx := _temp_index; _temp_index += 1
			var step_args := {"tex3d": tex3d, "geo": geo}
			if original.get("_skip") == true:
				step_args["_skip"] = true
			_keep_element_id(original.get("_id"), step_args)
			var step := {"op": "_read3d", "args": step_args, "from": null, "temp": idx, "builtin": true}
			if original.has("leadingComments"):
				step["leadingComments"] = original["leadingComments"]
			chain.push_back(step)
			current = idx
			continue

		if ot == "Write":
			var surface = _to_surface(original.get("surface"))
			if surface == null:
				_push_diag("S001", original, "write() requires a valid surface reference")
				continue
			if current == null:
				_push_diag("S005", original, "write() requires an input - cannot be first in chain")
				continue
			var idx := _temp_index; _temp_index += 1
			var step_args := {"tex": surface}
			_keep_element_id(original.get("_id"), step_args)
			var step := {"op": "_write", "args": step_args, "from": current, "temp": idx, "builtin": true}
			if original.has("leadingComments"):
				step["leadingComments"] = original["leadingComments"]
			chain.push_back(step)
			current = idx
			continue

		if ot == "Write3D":
			var tex3d = _ref3d(original.get("tex3d"), "vol", "tex3d")
			var geo = _ref3d(original.get("geo"), "geo", "geo")
			if tex3d == null or geo == null:
				_push_diag("S001", original, "write3d() requires tex3d and geo references")
				continue
			if current == null:
				_push_diag("S005", original, "write3d() requires an input - cannot be first in chain")
				continue
			var idx := _temp_index; _temp_index += 1
			var step_args := {"tex3d": tex3d, "geo": geo}
			_keep_element_id(original.get("_id"), step_args)
			var step := {"op": "_write3d", "args": step_args, "from": current, "temp": idx, "builtin": true}
			if original.has("leadingComments"):
				step["leadingComments"] = original["leadingComments"]
			chain.push_back(step)
			current = idx
			continue

		if ot == "Subchain":
			if original.has("subchainArgumentDiagnostics") and original.get("subchainArgumentDiagnostics") is Array:
				for report in original.get("subchainArgumentDiagnostics"):
					var entry := {
						"code": report.get("code"),
						"message": report.get("message"),
						"severity": report.get("severity"),
						"nodeId": original.get("id"),
					}
					if report.has("location") and report.get("location") != null:
						entry["location"] = report.get("location")
					_diagnostics.push_back(entry)
			if current == null:
				_push_diag("S005", original, "subchain() requires an input - cannot be first in chain")
				continue
			var begin_idx := _temp_index; _temp_index += 1
			var begin_step := {"op": "_subchain_begin", "args": {"name": original.get("name"), "id": original.get("id")}, "from": current, "temp": begin_idx, "builtin": true}
			if original.has("leadingComments"):
				begin_step["leadingComments"] = original["leadingComments"]
			chain.push_back(begin_step)
			current = begin_idx
			current = _process_chain(original.get("body"), current, chain, states, write_name, false, split_origins)
			var end_idx := _temp_index; _temp_index += 1
			var end_step := {"op": "_subchain_end", "args": {"name": original.get("name"), "id": original.get("id")}, "from": current, "temp": end_idx, "builtin": true}
			chain.push_back(end_step)
			current = end_idx
			continue

		# regular effect call
		var call := _resolve_call(original.duplicate())
		var effective_search = call["namespace"].get("searchOrder") if call.get("namespace") is Dictionary else _program_search_order
		var op_name = null
		var spec = null
		var candidate_names: Array = []
		if call.get("namespace") is Dictionary and call["namespace"].get("resolved"):
			candidate_names.push_back("%s.%s" % [call["namespace"]["resolved"], call["name"]])
		if effective_search is Array:
			for ns in effective_search:
				candidate_names.push_back("%s.%s" % [ns, call["name"]])
		for candidate in candidate_names:
			if candidate != null and reg.get_op(candidate) != null:
				op_name = candidate
				spec = reg.get_op(candidate)
				break
		if spec == null:
			_push_diag("S001", original, "Unknown effect: '%s'" % [call.get("name")])
			continue
		var effect_alias_warning = _check_effect_alias(op_name)
		if effect_alias_warning:
			_push_diag("S008", original, effect_alias_warning)
		if op_name == "prev":
			var idx := _temp_index; _temp_index += 1
			var prev_args := {"tex": {"kind": "output", "name": write_name}}
			var prev_step := {"op": op_name, "args": prev_args, "from": current, "temp": idx}
			var nsnap = _build_namespace_snapshot(call.get("namespace"))
			if nsnap != null:
				prev_step["namespace"] = nsnap
			if original.has("leadingComments"):
				prev_step["leadingComments"] = original["leadingComments"]
			chain.push_back(prev_step)
			current = idx
			continue
		# The element's names. An element written in a let was counted at the let and records none.
		var held_by_let: bool = original.get("heldByLet") == true or call.get("heldByLet") == true \
			or _let_call_positions.has(_source_position(original.get("loc")))
		var origin_op = _valid_draw_origin(call, op_name)
		var is_merge_origin: bool = origin_op != null and Migration.is_merge_or_rename_origin(origin_op, op_name)
		var is_split_step: bool = origin_op != null and not is_merge_origin and Migration.is_valid_split_origin(origin_op, op_name)
		var split_parent = split_origins.get(origin_op) if is_split_step else null
		var occurrence := ""
		var key_name := ""
		var kw_id = call["kwargs"].get("_id") if call.get("kwargs") is Dictionary else null
		if split_parent is Dictionary:
			occurrence = split_parent["occurrence"]
			key_name = split_parent["keyName"]
		else:
			occurrence = str(call["_letOccurrence"]) if (held_by_let and call.has("_letOccurrence")) \
				else (_occurrence_of(call) if held_by_let else _next_occurrence(_occurrence_of(call)))
			if not held_by_let:
				key_name = _key_name_for(occurrence, kw_id, original)
			elif call.has("_letKey"):
				key_name = _let_key_name(call, kw_id, original)
			else:
				key_name = occurrence
			if is_merge_origin:
				split_origins[origin_op] = {"occurrence": occurrence, "keyName": key_name}
		var is_starter = _is_starter_op(op_name)
		var starterless_root = current == null
		var allow_passthrough_root = allow_starterless and SURFACE_PASSTHROUGH_CALLS.has(op_name)
		if starterless_root and not is_starter and not allow_passthrough_root:
			_push_diag("S005", original)
			continue
		var starter_has_input = is_starter and current != null
		var legacy_1x := ShadersPragma.is_legacy_1x_edition({"shaders": _program_shaders})
		var from_input = null if (starter_has_input and legacy_1x) else current
		if starter_has_input and legacy_1x:
			_push_diag("S005", original)

		var resolved = _resolve_args(call, original, spec, op_name, chain, states, write_name)
		var args: Dictionary = resolved["args"]
		var arg_sources = resolved["argSources"]
		var authored_inputs: Array = resolved["authoredInputs"]

		var idx := _temp_index; _temp_index += 1
		var step := {"op": op_name, "args": args, "from": from_input, "temp": idx}
		if not held_by_let:
			step["occurrence"] = occurrence
			step["keyName"] = key_name
		if starter_has_input and not legacy_1x:
			step["inlineStarter"] = true
			if authored_inputs.size() > 0:
				step["authoredInputs"] = authored_inputs
		var nsnap = _build_namespace_snapshot(call.get("namespace"))
		if nsnap != null:
			step["namespace"] = nsnap
		if original.has("leadingComments"):
			step["leadingComments"] = original["leadingComments"]
		if original.get("kwargs") is Dictionary and original["kwargs"].size() > 0:
			step["rawKwargs"] = original["kwargs"]
		if arg_sources != null:
			step["argSources"] = arg_sources
		chain.push_back(step)
		current = idx
	return current

func _ref3d(node, vol_or_geo_kind: String, default_kind: String):
	if node is Dictionary and node.get("name"):
		var kind := default_kind
		if vol_or_geo_kind == "vol":
			kind = "vol" if node.get("type") == "VolRef" else "tex3d"
		else:
			kind = "geo"
		return {"kind": kind, "name": node["name"]}
	return null

func _arg(arr, i):
	return arr[i] if (arr is Array and i < arr.size()) else null

# Mutates `kwargs` in place, mapping deprecated aliases to their new names and
# emitting a deprecation warning per hit. Mirrors the reference resolveParamAliases.
func _resolve_param_aliases(op_name: String, kwargs: Dictionary) -> Array:
	var warnings: Array = []
	var aliases: Dictionary = reg.param_aliases().get(op_name, {})
	if aliases.is_empty():
		return warnings

	for old_name in aliases.keys():
		if not kwargs.has(old_name):
			continue

		var new_name: String = aliases[old_name]

		# If the new name is NOT already present, migrate the value.
		if not kwargs.has(new_name):
			kwargs[new_name] = kwargs[old_name]

		# Always remove the old key.
		kwargs.erase(old_name)

		# Always produce a warning.
		warnings.append(
			"param '%s' is deprecated, use '%s' instead. Aliases will be removed on %s." % [old_name, new_name, ALIAS_EOL_DATE]
		)

	return warnings

# Resolve every spec arg of a call into the compiled `args` dict (+ optional argSources sidecar),
# pushing diagnostics. Mirrors the per-type dispatch in the reference processChain.
func _resolve_args(call: Dictionary, original: Dictionary, spec: Dictionary, op_name: String, chain: Array, states: Array, write_name) -> Dictionary:
	var args := {}
	var arg_sources = null
	var kw = call.get("kwargs") if call.get("kwargs") is Dictionary else null
	if kw != null:
		for w in _resolve_param_aliases(op_name, kw):
			_push_diag("S007", call, w)
	var seen := {}
	var spec_args: Array = spec.get("args", []) if spec.get("args") is Array else []
	var call_args = call.get("args", [])
	var color_splat_limit: int = call.get("positionalsByIndex", {}).get("colorSplatLimit", call_args.size())
	var splat_values := {}
	var i := 0
	while i < spec_args.size():
		var def = spec_args[i]
		var dname = def.get("name")
		# A stored color fills its indexed r/g/b slots; a keyword replaces only its own component.
		if i < color_splat_limit and def.get("type") != "color" and dname == "r" and _spec_name(spec_args, i + 1) == "g" and _spec_name(spec_args, i + 2) == "b":
			var positional = _substitute(_arg(call_args, i))
			if positional is Dictionary and positional.get("type") == "Color":
				var components = positional["value"]
				splat_values = {"r": components[0], "g": components[1], "b": components[2]}
		if not (kw != null and kw.has(dname)) and splat_values.has(dname):
			args[dname] = splat_values[dname]
			i += 1
			continue
		var node = kw[dname] if (kw != null and kw.has(dname)) else _arg(call_args, i)
		node = _substitute(node)
		var arg_key = dname
		if kw != null and kw.has(dname):
			seen[dname] = true
		if node is Dictionary and node.get("type") == "Chain":
			var only_calls := true
			for entry in node.get("chain", []):
				if entry.get("type") != "Call":
					only_calls = false
			if not only_calls:
				_push_diag("S001", node["chain"][0], "Chain for argument '%s' in %s() may contain only effect calls" % [dname, call.get("name")])
				args[arg_key] = null
				i += 1
				continue

		# Array literal — additive numeric input form.
		if node is Dictionary and node.get("type") == "ArrayLiteral":
			var value: Array = []
			var has_non_finite := false
			for el in node.get("elements", []):
				if el.get("type") == "Number":
					var num = el.get("value")
					if not (num is float or num is int) or not is_finite(float(num)):
						_report_non_finite(el, dname, call, node.has("_varRef"))
						has_non_finite = true
					else:
						value.push_back(num)
				else:
					_push_diag("S002", el, "Array element must be a number for '%s' in %s()" % [dname, call.get("name")])
					value.push_back(0)
			if has_non_finite:
				var fallback = def.get("default")
				if fallback is Array:
					fallback = fallback.duplicate()
				elif def.get("type") == "vec3":
					fallback = [0, 0, 0]
				elif def.get("type") == "vec4":
					fallback = [0, 0, 0, 1]
				args[arg_key] = fallback
				i += 1
				continue
			args[arg_key] = value
			if arg_sources == null:
				arg_sources = {}
			arg_sources[arg_key] = "array"
			i += 1
			continue

		var dtype = def.get("type")
		if dtype == "surface":
			_resolve_surface_arg(node, def, args, arg_key, call, chain, states, write_name)
		elif node is Dictionary and node.get("type") == "Call" and node.get("args") is Array \
				and node["args"].size() == (3 if node.get("name") == "vec3" else 4) \
				and dtype == "color" and not node.has("kwargs") \
				and (node.get("name") == "vec3" or node.get("name") == "vec4"):
			# Color constructors preserve the supplied components,
			# independently of the parameter's default length. Invalid
			# constructor arity takes the branches below.
			var value: Array = []
			var has_non_finite := false
			for a in node["args"]:
				if a is Dictionary and a.get("type") == "Number":
					var num = a.get("value")
					if not (num is float or num is int) or not is_finite(float(num)):
						_push_diag("S002", a, "Argument out of range for '%s' in %s() (got %s, requires a finite number)" % [dname, call.get("name"), _js_value_string(num)])
						has_non_finite = true
					else:
						value.push_back(num)
				else:
					_push_diag("S002", a, "Argument out of range for '%s' in %s()" % [dname, call.get("name")])
					value.push_back(0)
			args[arg_key] = (def.get("default").duplicate() if def.get("default") is Array else def.get("default")) if has_non_finite else value
		elif dtype == "color":
			if node is Dictionary and node.get("type") == "String":
				_push_diag("S001", node, "String literal not allowed for color parameter '%s'" % [dname])
				args[arg_key] = def.get("default")
			elif node is Dictionary and node.get("type") == "Color":
				args[arg_key] = node.get("hex") if node.has("hex") else node.get("value")
			else:
				if node is Dictionary and node.get("type") != null:
					if node.get("type") == "Ident" and not STATE_VALUES.has(node.get("name")):
						_push_diag("S003", node)
					else:
						_push_diag("S002", node, "Argument out of range for '%s' in %s()" % [dname, call.get("name")])
				args[arg_key] = def.get("default")
		elif dtype == "vec2":
			args[arg_key] = _resolve_vecn_arg(node, def, dname, call, "vec2", 2, [0, 0])
		elif dtype == "vec3":
			args[arg_key] = _resolve_vecn_arg(node, def, dname, call, "vec3", 3, [0, 0, 0])
		elif dtype == "vec4":
			args[arg_key] = _resolve_vecn_arg(node, def, dname, call, "vec4", 4, [0, 0, 0, 1])
		elif dtype == "boolean":
			args[arg_key] = _resolve_boolean_arg(node, def, dname, call)
		elif dtype == "member":
			args[arg_key] = _resolve_member_arg(node, def, call)
		elif dtype == "volume":
			args[arg_key] = _resolve_vol_geo_arg(node, def, dname, call, "vol")
		elif dtype == "geometry":
			args[arg_key] = _resolve_vol_geo_arg(node, def, dname, call, "geo")
		elif dtype == "string":
			args[arg_key] = _resolve_string_arg(node, def, op_name, original)
		else:
			args[arg_key] = _resolve_numeric_arg(node, def, dname, call, spec, args)
		i += 1

	if call_args.size() > spec_args.size():
		var extra = call_args[spec_args.size()]
		_push_diag("S009", extra if extra != null else call,
			"Too many positional arguments for %s(): '%s' takes %d" % [call.get("name"), call.get("name"), spec_args.size()])

	if kw != null and kw.has("_id"):
		_keep_element_id(kw["_id"], args)
		seen["_id"] = true

	# _skip meta-argument
	if kw != null and kw.has("_skip"):
		var skip_node = kw["_skip"]
		if skip_node is Dictionary and skip_node.get("type") == "Boolean":
			args["_skip"] = skip_node.get("value")
		else:
			args["_skip"] = false
		seen["_skip"] = true

	# _id meta-argument (2.x element state identity)
	if kw != null and kw.has("_id"):
		var id_node = kw["_id"]
		if id_node is Dictionary and id_node.get("type") == "String":
			var id_val := str(id_node.get("value", ""))
			if _is_valid_element_id(id_val):
				args["_id"] = id_val
				_element_id_records.append({"args": args, "id": id_val, "at": id_node, "scope": ""})
			else:
				_push_diag("S001", id_node, "Invalid _id '%s' for %s() (must match [A-Za-z][A-Za-z0-9_]*)" % [id_val, call.get("name")])
		else:
			_push_diag("S001", id_node, "_id for %s() must be a quoted string identifier" % [call.get("name")])
		seen["_id"] = true

	# Collect authored input-texture parameter names (surface/volume/geometry) for inline starter binding.
	var authored_inputs: Array = []
	var pos_count: int = call.get("args", []).size() if call.get("args") is Array else 0
	for si in range(spec_args.size()):
		var sdef = spec_args[si]
		if not (sdef is Dictionary):
			continue
		var stype = sdef.get("type")
		if stype != "surface" and stype != "volume" and stype != "geometry":
			continue
		var sname = sdef.get("name")
		if (kw != null and kw.has(sname)) or si < pos_count:
			authored_inputs.append(sname)

	# unknown kwargs
	if kw != null:
		for key in kw.keys():
			if not seen.has(key):
				_push_diag("S001", kw[key], "Unknown argument '%s' for %s()" % [key, call.get("name")])

	return {"args": args, "argSources": arg_sources, "authoredInputs": authored_inputs}

func _find_element_id_record(step_args) -> Dictionary:
	if not (step_args is Dictionary):
		return {}
	for rec in _element_id_records:
		if is_same(rec["args"], step_args):
			return rec
	return {}

func _collect_id_steps(node, out_steps: Array) -> void:
	if node == null:
		return
	if node is Array:
		for item in node:
			_collect_id_steps(item, out_steps)
		return
	if not (node is Dictionary):
		return
	if node.get("chain") is Array:
		for step in node["chain"]:
			if step is Dictionary and not _find_element_id_record(step.get("args")).is_empty():
				out_steps.append(step)
	for key in ["then", "elif", "else", "body"]:
		if node.has(key):
			_collect_id_steps(node[key], out_steps)

func _check_duplicate_element_ids(plans: Array) -> void:
	if _element_id_records.is_empty():
		return
	var steps: Array = []
	_collect_id_steps(plans, steps)
	var by_id := {}
	for step in steps:
		var rec: Dictionary = _find_element_id_record(step.get("args"))
		if rec.is_empty():
			continue
		var scope: String = str(rec.get("scope", ""))
		if not scope.is_empty():
			step["idScope"] = scope
		var key: String = scope + String.chr(0) + str(rec["id"])
		if not by_id.has(key):
			by_id[key] = []
		by_id[key].append({"id": str(rec["id"]), "at": rec["at"], "step": step})
	for records in by_id.values():
		if records.size() <= 1:
			continue
		records.sort_custom(func(a, b): return int(a["step"].get("temp", 0)) < int(b["step"].get("temp", 0)))
		var id_str: String = str(records[0]["id"])
		for idx in range(1, records.size()):
			var entry: Dictionary = records[idx]
			entry["step"]["idDuplicate"] = true
			_push_diag("S010", entry["at"], 'Duplicate _id: "%s": another element, compiled before this one, keeps it' % id_str)

static func _is_valid_element_id(s: String) -> bool:
	if s.is_empty():
		return false
	var c0 := s[0]
	if not ((c0 >= "a" and c0 <= "z") or (c0 >= "A" and c0 <= "Z")):
		return false
	for idx in range(1, s.length()):
		var c := s[idx]
		if not ((c >= "a" and c <= "z") or (c >= "A" and c <= "Z") or (c >= "0" and c <= "9") or c == "_"):
			return false
	return true

func _spec_name(spec_args: Array, i: int):
	if i < spec_args.size() and spec_args[i] is Dictionary:
		return spec_args[i].get("name")
	return null

func _resolve_surface_arg(node, def: Dictionary, args: Dictionary, arg_key, call: Dictionary, chain: Array, states: Array, write_name) -> void:
	if node is Dictionary and node.get("type") == "String":
		_push_diag("S001", node, "String literal not allowed for surface parameter '%s'" % [def.get("name")])
		args[arg_key] = (_to_surface({"type": "Ident", "name": def.get("default")}) if def.get("default") else null)
		return
	var surf = null
	var invalid_starter_chain := false
	var starter = _get_starter_info(node) if node != null else null
	if node is Dictionary and node.get("type") == "Read" and node.get("surface"):
		surf = _to_surface(node["surface"])
	var inline_surface = surf if surf != null else _call_to_surface(node)
	if inline_surface != null:
		surf = inline_surface
	elif node is Dictionary and node.get("type") == "Chain":
		var idx = _process_chain(node["chain"], null, chain, states, write_name, true)
		if idx != null:
			surf = {"kind": "temp", "index": idx}
	elif node is Dictionary and node.get("type") == "Call":
		var idx = _process_chain([node], null, chain, states, write_name, true)
		if idx != null:
			surf = {"kind": "temp", "index": idx}
	elif starter != null:
		_push_diag("S005", starter.get("call"))
		invalid_starter_chain = true
	else:
		surf = _to_surface(node)
	if surf == null:
		if invalid_starter_chain:
			args[arg_key] = surf
			return
		if not def.get("default"):
			if node == null:
				_push_diag("S001", call, "Missing required surface argument '%s' for %s()" % [def.get("name"), call.get("name")])
			elif node.get("type") == "Ident" and not _symbols.has(node.get("name")):
				_push_diag("S003", node, "Undefined variable '%s' for '%s' in %s()" % [node.get("name"), def.get("name"), call.get("name")])
			else:
				var node_name = node.get("name")
				if node_name == null and node.get("path") is Array:
					node_name = ".".join(node["path"])
				if node_name == null:
					node_name = node.get("value")
				if node_name == null:
					node_name = node.get("type") if node.get("type") != null else "invalid"
				_push_diag("S001", node, "Invalid surface reference '%s' for '%s' in %s()" % [node_name, def.get("name"), call.get("name")])
		if def.get("default"):
			surf = _to_surface({"type": "Ident", "name": def.get("default")})
			if surf == null:
				surf = {"kind": "pipeline", "name": def.get("default")}
	args[arg_key] = surf

func _resolve_vecn_arg(node, def: Dictionary, dname, call: Dictionary, ctor: String, n: int, zero: Array):
	var fallback: Array = def.get("default").duplicate() if def.get("default") is Array else zero.duplicate()
	if node is Dictionary and node.get("type") == "String":
		_push_diag("S001", node, "String literal not allowed for %s parameter '%s'" % [ctor, dname])
		return fallback
	if node is Dictionary and node.get("type") == "Call" and node.get("name") == ctor \
			and (ctor != "vec2" or not node.has("kwargs")) and node.get("args") is Array and node["args"].size() == n:
		var value: Array = []
		var has_non_finite := false
		for a in node["args"]:
			if a is Dictionary and a.get("type") == "Number":
				var num = a.get("value")
				if not (num is float or num is int) or not is_finite(float(num)):
					_push_diag("S002", a, "Argument out of range for '%s' in %s() (got %s, requires a finite number)" % [dname, call.get("name"), _js_value_string(num)])
					has_non_finite = true
				else:
					value.push_back(num)
			elif ctor == "vec3" and a is Dictionary and AUTOMATION_FIELDS.has(a.get("type")):
				value.push_back(_compile_automation_descriptor(a))
			else:
				_push_diag("S002", a, "Argument out of range for '%s' in %s()" % [dname, call.get("name")])
				value.push_back(0)
		if has_non_finite:
			return fallback
		return value
	if ctor != "vec2" and node is Dictionary and node.get("type") == "Color":
		return node["value"].slice(0, n)
	if node is Dictionary and node.get("type") != null:
		if node.get("type") == "Ident" and not STATE_VALUES.has(node.get("name")):
			_push_diag("S003", node)
		else:
			_push_diag("S002", node, "Argument out of range for '%s' in %s()" % [dname, call.get("name")])
	return fallback

# Mirror of reference lang/validator.js isOwnChoice(): a bare name the
# parameter defines itself, as an inline choice or a member of its enum, means
# that value even where it shadows a state value such as `seed` or `a`. The
# unparser writes choices by bare name, so `geometry: seed` and `channel: a`
# must read back as written.
func _is_own_choice(def: Dictionary, name) -> bool:
	if def.get("choices") is Dictionary:
		var choice_val = def["choices"].get(name)
		if choice_val is float or choice_val is int:
			return true
	var enum_path = def.get("enumPath") if def.get("enumPath") != null else def.get("enum")
	if enum_path == null:
		return false
	var resolved = _resolve_enum(EnumPaths.apply_enum_prefix([name], EnumPaths.normalize_member_path(enum_path)))
	return (resolved is float or resolved is int)

func _resolve_boolean_arg(node, def: Dictionary, dname, call: Dictionary):
	if node is Dictionary and node.get("type") == "String":
		_push_diag("S001", node, "String literal not allowed for boolean parameter '%s'" % [dname])
		return (bool(def.get("default")) if def.get("default") != null else false)
	if node is Dictionary and node.get("type") == "Boolean":
		return bool(node.get("value"))
	if node is Dictionary and node.get("type") == "Number":
		return node.get("value") != 0
	if node is Dictionary and node.get("type") == "Func":
		# {fn:(state)=>!!fn, _ast} -> {_ast} after JSON (the live fn drops)
		return {"_ast": node}
	if node is Dictionary and node.get("type") == "Ident" and STATE_VALUES.has(node.get("name")):
		return {}  # {fn:(state)=>!!state[key]} -> {} after JSON
	if node is Dictionary and node.get("type") == "Ident" and not STATE_VALUES.has(node.get("name")):
		_push_diag("S003", node)
	elif node is Dictionary and node.get("type") != null and node.get("type") != "Ident":
		_push_diag("S002", node, "Argument out of range for '%s' in %s()" % [dname, call.get("name", "?")])
	return (bool(def.get("default")) if def.get("default") != null else false)

func _resolve_member_arg(node, def: Dictionary, call: Dictionary):
	if node is Dictionary and node.get("type") == "String":
		_push_diag("S001", node, "String literal not allowed for member/enum parameter '%s'" % [def.get("name")])
		return def.get("default")
	var prefix = EnumPaths.normalize_member_path(def.get("enumPath") if def.get("enumPath") != null else def.get("enum"))
	var path = null
	if node is Dictionary and node.get("type") == "Member":
		path = EnumPaths.normalize_member_path(node.get("path"))
	elif node is Dictionary and (node.get("type") == "Number" or node.get("type") == "Boolean"):
		return (1 if node.get("value") else 0) if node.get("type") == "Boolean" else node.get("value")
	elif node is Dictionary and node.get("type") == "Ident" and STATE_VALUES.has(node.get("name")) and not _is_own_choice(def, node.get("name")):
		return {}  # {fn:(state)=>state[key]} -> {} after JSON
	elif node is Dictionary and node.get("type") == "Ident":
		path = [node.get("name")]
	if path == null:
		path = EnumPaths.normalize_member_path(def.get("default"))
	var resolved = _resolve_enum(path) if path != null else null
	resolved = _enum_num(resolved)
	if not (resolved is float or resolved is int):
		path = EnumPaths.apply_enum_prefix(path if path != null else [], prefix)
		if prefix != null and path != null and not EnumPaths.path_starts_with(path, prefix):
			_push_diag("S001", node if node != null else call, "Invalid enum value for '%s': expected path starting with '%s'" % [def.get("name"), ".".join(prefix)])
			path = prefix.duplicate()
		resolved = _resolve_enum(path) if path != null else null
		resolved = _enum_num(resolved)
	if not (resolved is float or resolved is int):
		var fallback = EnumPaths.normalize_member_path(def.get("default"))
		var fv = _resolve_enum(fallback) if fallback != null else null
		fv = _enum_num(fv)
		resolved = fv if (fv is float or fv is int) else 0
	if node is Dictionary and node.get("type") == "Member" and path != null:
		node["path"] = path.duplicate()
	return resolved

# Collapse a leaf-or-number into a plain number (or leave as-is if neither).
func _enum_num(resolved):
	if resolved is Dictionary and resolved.get("type") == "Number":
		return resolved.get("value")
	if resolved is Dictionary and resolved.get("type") == "Boolean":
		return 1 if resolved.get("value") else 0
	return resolved

func _resolve_vol_geo_arg(node, def: Dictionary, dname, call: Dictionary, kind: String):
	var label := "volume" if kind == "vol" else "geometry"
	if node is Dictionary and node.get("type") == "String":
		_push_diag("S001", node, "String literal not allowed for %s parameter '%s'" % [label, dname])
		return ({"kind": kind, "name": def.get("default")} if def.get("default") else null)
	var rx := RegEx.new()
	rx.compile("^%s[0-7]$" % kind)
	if node is Dictionary and node.get("type") == "Read3D" and node.get("tex3d") and not node.get("geo"):
		var nm = node["tex3d"].get("name")
		if rx.search(nm) != null:
			return {"kind": kind, "name": nm}
		_push_diag("S001", node, "Invalid %s reference '%s' in read3d() for '%s' - expected %s0-%s7" % [label, nm, dname, kind, kind])
		return ({"kind": kind, "name": def.get("default")} if def.get("default") else null)
	var ref_type := "VolRef" if kind == "vol" else "GeoRef"
	if node is Dictionary and node.get("type") == ref_type:
		return {"kind": kind, "name": node.get("name")}
	if node is Dictionary and node.get("type") == "Ident":
		var nm = node.get("name")
		if nm == "none":
			return {"kind": kind, "name": "none"}
		if rx.search(nm) != null:
			return {"kind": kind, "name": nm}
		_push_diag("S001", node, "Invalid %s reference '%s' for '%s' - expected %s0-%s7 or none" % [label, nm, dname, kind, kind])
		return ({"kind": kind, "name": def.get("default")} if def.get("default") else null)
	if node == null and def.get("default"):
		return {"kind": kind, "name": def.get("default")}
	return null

func _resolve_string_arg(node, def: Dictionary, op_name: String, original):
	var func_name: String = op_name.split(".")[-1] if op_name.contains(".") else op_name
	var allowlist_key := "%s.%s" % [func_name, def.get("name")]
	if not ALLOWED_STRING_PARAMS.has(allowlist_key):
		_push_diag("S001", node if node != null else original, "String parameter '%s' on effect '%s' is NOT in the allowed string params list. String params are strictly controlled - use enums or choices instead." % [def.get("name"), func_name])
		return def.get("default")
	if node is Dictionary and node.get("type") == "String":
		return node.get("value")
	if node is Dictionary and node.get("type") == "Ident" and def.get("choices") is Dictionary:
		if def["choices"].has(node.get("name")):
			return def["choices"][node["name"]]
		_push_diag("S001", node, "Invalid choice '%s' for string parameter '%s'" % [node.get("name"), def.get("name")])
		return def.get("default")
	if node != null:
		_push_diag("S001", node, "String parameter '%s' requires a quoted string literal, got %s" % [def.get("name"), node.get("type")])
		return def.get("default")
	return def.get("default")

func _report_non_finite(node: Dictionary, dname, call: Dictionary, from_let: bool) -> void:
	# The reference clones let expressions through JSON before substitution.
	var source = node
	if from_let:
		source = node.duplicate()
		source["value"] = null
	var got = "null" if from_let else _js_value_string(source.get("value"))
	_push_diag("S002", source, "Argument out of range for '%s' in %s() (got %s, requires a finite number)" % [dname, call.get("name"), got])

func _resolve_numeric_arg(node, def: Dictionary, dname, call: Dictionary, spec: Dictionary, args: Dictionary):
	if node is Dictionary and node.get("type") == "String":
		_push_diag("S001", node, "String literal not allowed for numeric parameter '%s' - strings are only valid for type: \"string\" parameters" % [dname])
		return def.get("default")
	if node is Dictionary and (node.get("type") == "Number" or node.get("type") == "Boolean"):
		var raw_val = (1 if node.get("value") else 0) if node.get("type") == "Boolean" else node.get("value")
		var is_legacy_1x := ShadersPragma.is_legacy_1x_edition({"shaders": _program_shaders})
		if not is_legacy_1x and def.get("type") == "int":
			var coerced := DiscreteInt.coerce_discrete_int(raw_val, def.get("min"), def.get("max"))
			if not coerced["ok"]:
				var detail: String
				if coerced["reason"] == "non-finite":
					detail = "Integer parameter '%s' in %s() requires a finite number (got %s)" % [dname, call.get("name"), str(raw_val)]
				else:
					detail = "Integer parameter '%s' in %s() must round to an exact integer within |value| < %d (got %s)" % [dname, call.get("name"), DiscreteInt.DISCRETE_INT_LIMIT, str(raw_val)]
				_push_diag("S016", node, detail)
				return def.get("default")
			if coerced["out_of_range"]:
				_push_diag("S002", node, "Argument out of range for '%s' in %s() (got %s, clamped to %s)" % [dname, call.get("name"), _js_value_string(coerced["rounded"]), _js_value_string(coerced["value"])])
			var int_val = coerced["value"]
			if node.has("_varRef"):
				int_val = {"_varRef": node["_varRef"], "value": int_val}
			return int_val
		if not (raw_val is float or raw_val is int) or not is_finite(float(raw_val)):
			_report_non_finite(node, dname, call, node.has("_varRef"))
			if node.has("_varRef"):
				return {"_varRef": node["_varRef"], "value": def.get("default")}
			return def.get("default")
		var value = raw_val
		var clamped = _clamp(value, def.get("min"), def.get("max"))
		if clamped != value:
			_push_diag("S002", node, "Argument out of range for '%s' in %s() (got %s, clamped to %s)" % [dname, call.get("name"), _js_value_string(value), _js_value_string(clamped)])
		value = clamped
		if node.has("_varRef"):
			value = {"_varRef": node["_varRef"], "value": value}
		return value
	if node is Dictionary and node.get("type") == "Func":
		var v := {"_ast": node}  # {fn, min, max, _ast} -> {min, max, _ast} after JSON
		if def.get("min") != null:
			v["min"] = def.get("min")
		if def.get("max") != null:
			v["max"] = def.get("max")
		return v
	if node is Dictionary and node.get("type") == "Oscillator":
		return _compile_automation_descriptor(node)
	if node is Dictionary and node.get("type") == "Midi":
		return _compile_automation_descriptor(node)
	if node is Dictionary and node.get("type") == "Audio":
		return _compile_automation_descriptor(node)
	if node is Dictionary and node.get("type") == "Member":
		var cur = _resolve_enum(node.get("path"))
		if cur is float or cur is int:
			var value = _clamp(cur, def.get("min"), def.get("max"))
			if value != cur:
				_push_diag("S002", node, "Argument out of range for '%s' in %s() (got %s, clamped to %s)" % [dname, call.get("name"), _js_value_string(cur), _js_value_string(value)])
			return value
		if cur is bool:
			var num = 1 if cur else 0
			var value = _clamp(num, def.get("min"), def.get("max"))
			if value != num:
				_push_diag("S002", node, "Argument out of range for '%s' in %s() (got %s, clamped to %s)" % [dname, call.get("name"), _js_value_string(num), _js_value_string(value)])
			return value
		_push_diag("S001", node, "Cannot resolve enum value for '%s': '%s'" % [dname, (".".join(node["path"]) if node.get("path") is Array else (node.get("name") if node.get("name") else "unknown"))])
		return def.get("default")
	if node is Dictionary and node.get("type") == "Ident" and STATE_VALUES.has(node.get("name")) and not _is_own_choice(def, node.get("name")):
		# {fn:(state)=>state[key], min, max, _ast} -> {min, max, _ast} after JSON
		var v := {"_ast": node}
		if def.get("min") != null:
			v["min"] = def.get("min")
		if def.get("max") != null:
			v["max"] = def.get("max")
		return v
	if node is Dictionary and node.get("type") == "Ident" and def.get("enum"):
		var prefix = EnumPaths.normalize_member_path(def.get("enum"))
		var path = (prefix + [node.get("name")]) if prefix != null else [node.get("name")]
		var resolved = _resolve_enum(path)
		if resolved is float or resolved is int:
			return _clamp(resolved, def.get("min"), def.get("max"))
		if resolved is Dictionary and resolved.get("type") == "Number":
			return _clamp(resolved.get("value"), def.get("min"), def.get("max"))
		_push_diag("S003", node)
		return def.get("default")
	if node is Dictionary and node.get("type") == "Ident" and def.get("choices") is Dictionary:
		var choice_val = def["choices"].get(node.get("name"))
		if choice_val is float or choice_val is int:
			return _clamp(choice_val, def.get("min"), def.get("max"))
		_push_diag("S003", node)
		return def.get("default")
	# default
	if node is Dictionary and node.get("type") == "Ident" and not STATE_VALUES.has(node.get("name")):
		_push_diag("S003", node)
	elif node is Dictionary and node.get("type") != null and node.get("type") != "Ident":
		_push_diag("S002", node, "Argument out of range for '%s' in %s()" % [dname, call.get("name")])
	if def.get("defaultFrom"):
		var ref_key = def.get("defaultFrom")
		for d in spec.get("args", []):
			if d.get("name") == def.get("defaultFrom"):
				ref_key = d.get("name")
				break
		if args.has(ref_key):
			return args[ref_key]
		return def.get("default")
	return def.get("default")

# Compile automation descriptors without flattening nested numeric sources.
func _resolve_automation_enum(node, enum_name: String, fallback, valid_values: Array,
		descriptor_name: String, field_name: String):
	var resolved = null
	if node is Dictionary and node.get("type") == "Number":
		resolved = node.get("value")
	elif node is Dictionary and node.get("type") == "Member":
		resolved = _resolve_enum(node.get("path"))
	elif node is Dictionary and node.get("type") == "Ident":
		resolved = _resolve_enum([enum_name, node.get("name")])
	resolved = _enum_num(resolved)
	if (resolved is float or resolved is int) and floorf(float(resolved)) == float(resolved) \
			and valid_values.has(int(resolved)):
		return resolved
	if node is Dictionary and node.get("type") == "String":
		_push_diag("S001", node, "String literal not allowed for %s() %s" % [descriptor_name, field_name])
	else:
		var message := "%s() %s must resolve to a supported enum value" % [descriptor_name, field_name]
		if descriptor_name == "audio" and field_name == "band":
			message = "audio() band must resolve to an integer from 0 to 4 (got %s)" % _js_value_string(resolved)
		_push_diag("S002", node, message)
	return fallback

func _reject_automation_number(code: String, node, message: String, fallback, options: Dictionary):
	options["invalid"] = true
	_push_diag(code, node, message)
	return fallback

func _resolve_automation_number(node, descriptor_name: String, field_name: String, fallback,
		options: Dictionary = {}, depth: int = 0):
	if node == null:
		return fallback
	var value = null
	var node_type = node.get("type") if node is Dictionary else null
	if node_type == "Number":
		value = node.get("value")
	elif options.get("allowBoolean", false) and node_type == "Boolean":
		value = 1 if node.get("value") else 0
	elif node_type == "Member" and options.get("allowMember", true):
		value = _enum_num(_resolve_enum(node.get("path")))
	elif AUTOMATION_FIELDS.has(node_type) and options.get("allowAutomation", false):
		var compiled = _compile_automation_descriptor(node, depth + 1)
		if compiled is Dictionary and compiled.get("_invalid", false):
			options["invalid"] = true
		return compiled
	elif node_type == "String":
		return _reject_automation_number("S001", node,
			"String literal not allowed for %s() %s" % [descriptor_name, field_name], fallback, options)
	elif node_type == "Ident":
		return _reject_automation_number("S003", node,
			"Undefined automation source '%s' for %s() %s" % [node.get("name"), descriptor_name, field_name], fallback, options)
	else:
		return _reject_automation_number("S002", node,
			"%s() %s must be a number%s" % [descriptor_name, field_name,
				(" or automation source" if options.get("allowAutomation", false) else "")], fallback, options)

	if not (value is float or value is int) or not is_finite(float(value)):
		return _reject_automation_number("S002", node,
			"%s() %s must resolve to a finite number" % [descriptor_name, field_name], fallback, options)
	if options.get("integer", false) and floorf(float(value)) != float(value):
		return _reject_automation_number("S002", node,
			"%s() %s must be an integer" % [descriptor_name, field_name], fallback, options)
	if options.has("min") and value < options["min"]:
		return _reject_automation_number("S002", node,
			"%s() %s must be at least %s (got %s)" % [descriptor_name, field_name,
				_js_value_string(options["min"]), _js_value_string(value)], fallback, options)
	if options.has("max") and value > options["max"]:
		return _reject_automation_number("S002", node,
			"%s() %s must be at most %s (got %s)" % [descriptor_name, field_name,
				_js_value_string(options["max"]), _js_value_string(value)], fallback, options)
	if options.get("clamp01", false):
		return clampf(float(value), 0.0, 1.0)
	return value

func _compile_automation_descriptor(node: Dictionary, depth: int = 0):
	if depth > MAX_AUTOMATION_DEPTH:
		_push_diag("S001", node, "Automation nesting exceeds the maximum depth of %d" % MAX_AUTOMATION_DEPTH)
		return 0

	if node.get("type") == "Oscillator":
		var value := {
			"type": "Oscillator",
			"oscType": _resolve_automation_enum(node.get("oscType"), "oscKind", 0,
				[0, 1, 2, 3, 4, 5, 6], "osc", "type"),
			"min": _resolve_automation_number(node.get("min"), "osc", "min", 0,
				{"allowBoolean": true, "allowAutomation": true, "clamp01": true}, depth),
			"max": _resolve_automation_number(node.get("max"), "osc", "max", 1,
				{"allowBoolean": true, "allowAutomation": true, "clamp01": true}, depth),
			"speed": _resolve_automation_number(node.get("speed"), "osc", "speed", 1,
				{"allowBoolean": true, "allowAutomation": true}, depth),
			"offset": _resolve_automation_number(node.get("offset"), "osc", "offset", 0,
				{"allowBoolean": true, "allowAutomation": true}, depth),
			"seed": _resolve_automation_number(node.get("seed"), "osc", "seed", 1,
				{"allowBoolean": true, "allowAutomation": true}, depth),
			"_ast": node,
		}
		if node.has("_varRef"):
			value["_varRef"] = node["_varRef"]
		return value

	if node.get("type") == "Midi":
		var mode = _resolve_automation_enum(node.get("mode"), "midiMode", 4,
			[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10], "midi", "mode")
		var has_zone := node.has("zone")
		var zone = _resolve_automation_enum(node.get("zone"), "midiZone", null,
			[0, 1], "midi", "zone") if has_zone else null
		var selection_invalid := has_zone and zone == null
		var members = null
		var member_options := {"integer": true, "min": 1, "max": 15, "allowMember": false}
		if node.has("members"):
			members = _resolve_automation_number(node["members"], "midi", "members", null, member_options, depth)
			selection_invalid = selection_invalid or not has_zone or member_options.get("invalid", false)
		if has_zone and node.has("channel"):
			selection_invalid = true
		var channel_options := {"integer": true, "min": 1, "max": 16, "allowMember": false}
		var channel = null if has_zone else _resolve_automation_number(
			node.get("channel"), "midi", "channel", 1, channel_options, depth)
		var cc_options := {"integer": true, "min": 0, "max": 31 if mode == 6 else 127, "allowMember": false}
		var cc = null
		if node.has("cc") or mode == 5 or mode == 6:
			cc = _resolve_automation_number(node.get("cc"), "midi", "cc", 1, cc_options, depth)
		var nrpn = null
		var nrpn_options := {"integer": true, "min": 0, "max": 16382, "allowMember": false}
		if node.has("nrpn") or mode == 7:
			if not node.has("nrpn"):
				_push_diag("S002", node, "midi() nrpn mode requires a parameter number")
				selection_invalid = true
			nrpn = _resolve_automation_number(node.get("nrpn"), "midi", "nrpn", null, nrpn_options, depth)
			selection_invalid = selection_invalid or nrpn_options.get("invalid", false)
		var value := {
			"type": "Midi",
			"mode": mode,
			"min": _resolve_automation_number(node.get("min"), "midi", "min", 0,
				{"allowBoolean": true, "allowAutomation": true, "clamp01": true}, depth),
			"max": _resolve_automation_number(node.get("max"), "midi", "max", 1,
				{"allowBoolean": true, "allowAutomation": true, "clamp01": true}, depth),
			"sensitivity": _resolve_automation_number(node.get("sensitivity"), "midi", "sensitivity", 1,
				{"allowBoolean": true, "allowAutomation": true}, depth),
			"_ast": node,
		}
		for entry in [["channel", channel], ["zone", zone], ["members", members], ["cc", cc], ["nrpn", nrpn]]:
			if entry[1] != null:
				value[entry[0]] = entry[1]
		if selection_invalid or channel_options.get("invalid", false) or cc_options.get("invalid", false):
			value["_invalid"] = true
		for field in ["name", "id"]:
			if node.has(field):
				var string_value = _resolve_automation_string(node[field], "midi", field)
				if string_value != null:
					value[field] = string_value
		if node.has("_varRef"):
			value["_varRef"] = node["_varRef"]
		return value

	if node.get("type") == "Audio":
		var band = _resolve_automation_enum(node.get("band"), "audioBand", null,
			[0, 1, 2, 3, 4], "audio", "band")
		var min_options := {"allowAutomation": true, "allowMember": false, "clamp01": true}
		var max_options := {"allowAutomation": true, "allowMember": false, "clamp01": true}
		var min_value = _resolve_automation_number(node.get("min"), "audio", "min", 0, min_options, depth)
		var max_value = _resolve_automation_number(node.get("max"), "audio", "max", 1, max_options, depth)
		var channel = null
		var valid_channel := true
		if node.has("channel"):
			var channel_node = node["channel"]
			if channel_node is Dictionary and channel_node.get("type") == "Number" \
					and floorf(float(channel_node.get("value"))) == float(channel_node.get("value")) \
					and channel_node.get("value") >= 1 and channel_node.get("value") <= 32:
				channel = channel_node.get("value")
			else:
				valid_channel = false
				if channel_node is Dictionary and channel_node.get("type") == "String":
					_push_diag("S001", channel_node, "String literal not allowed for audio() channel")
				else:
					var got = channel_node.get("value", channel_node.get("name", channel_node.get("type"))) \
						if channel_node is Dictionary else null
					_push_diag("S002", channel_node,
						"audio() channel must be a positive integer from 1 to 32 (got %s)" % _js_value_string(got))
		var name = _resolve_automation_string(node.get("name"), "audio", "name") if node.has("name") else null
		var id = _resolve_automation_string(node.get("id"), "audio", "id") if node.has("id") else null
		var value := {
			"type": "Audio",
			"min": min_value,
			"max": max_value,
			"_invalid": band == null or min_options.get("invalid", false) or max_options.get("invalid", false)
				or not valid_channel or (node.has("name") and name == null) or (node.has("id") and id == null),
			"_ast": node,
		}
		if band != null:
			value["band"] = band
		if channel != null:
			value["channel"] = channel
		if name != null:
			value["name"] = name
		if id != null:
			value["id"] = id
		if node.has("_varRef"):
			value["_varRef"] = node["_varRef"]
		return value

	return 0

func _resolve_automation_string(param, kind: String, param_name: String):
	if param == null:
		return null
	var allowlist_key := "%s.%s" % [kind, param_name]
	if not ALLOWED_STRING_PARAMS.has(allowlist_key):
		_push_diag("S001", param, "String parameter '%s' is not allowlisted" % [allowlist_key])
		return null
	if not (param is Dictionary) or param.get("type") != "String":
		_push_diag("S001", param, "%s() %s requires a quoted string" % [kind, param_name])
		return null
	var raw: String = str(param.get("value", ""))
	if raw.is_empty():
		_push_diag("S001", param, "%s() %s must not be empty" % [kind, param_name])
		return null
	return _decode_json_string_literal_content(raw)

func _decode_json_string_literal_content(raw: String) -> String:
	var json := JSON.new()
	if json.parse('"' + raw + '"') == OK and json.data is String:
		return json.data
	var decoded := ""
	var i := 0
	var escapes := {
		"'": "'", '"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t",
		"b": "\b", "f": "\f", "v": "\v", "0": String.chr(0),
	}
	while i < raw.length():
		if raw[i] != "\\" or i + 1 >= raw.length():
			decoded += raw[i]
			i += 1
			continue
		i += 1
		var next: String = raw[i]
		decoded += escapes[next] if escapes.has(next) else "\\" + next
		i += 1
	return decoded
