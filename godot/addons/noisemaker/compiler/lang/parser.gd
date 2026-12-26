# parser.gd — recursive-descent parser for the Polymorphic DSL. Port of the REFERENCE
# shaders/src/lang/parser.js (cross-checked vs noisemaker-for-unity Parser.cs). Sources: upstream
# noisemaker + noisemaker-for-unity ONLY.
#
# Consumes the lexer's token stream (Token instances) and returns the Program AST as nested
# Dictionaries (heterogeneous, JSON-diffable). Constant arithmetic is folded at parse time; osc /
# midi / audio / from / read / read3d calls are transformed into dedicated nodes.
#
# GDScript adaptations vs the JS:
#   - No exceptions. The reference throws SyntaxError to abort; here _fail() push_errors and sets the
#     _err flag, and the recursive functions short-circuit on it. The VALID corpus never hits an
#     error path (those are syntax errors), so the AST is only ever produced for well-formed input —
#     error-text parity is out of scope for graph-parity, exactly as for the lexer.
#   - Token lookahead goes through _type_at()/_tok() (out-of-range Array indexing ERRORS in GDScript,
#     unlike JS `undefined`); _peek() clamps to the trailing EOF token.
#   - `?.` -> .get()/guards; object spreads -> Dictionary.duplicate(); structuredClone -> duplicate(true).
#   - Number values are GDScript floats; the parity gate re-parses both sides' JSON into JS numbers,
#     so 5 and 5.0 compare equal (only true precision differences would surface).
extends RefCounted

const Token := preload("res://addons/noisemaker/compiler/lang/token.gd")
const Tags := preload("res://addons/noisemaker/compiler/lang/tags.gd")
const Diagnostics := preload("res://addons/noisemaker/compiler/lang/diagnostics.gd")
const ShadersPragma := preload("res://addons/noisemaker/compiler/lang/shaders_pragma.gd")

# Token types that can begin an expression (reference exprStartTokens).
const EXPR_START := [
	"PLUS", "MINUS", "NUMBER", "HEX", "FUNC", "STRING",
	"IDENT", "OUTPUT_REF", "SOURCE_REF", "VOL_REF", "GEO_REF", "MESH_REF",
	"XYZ_REF", "VEL_REF", "RGBA_REF", "LPAREN", "LBRACKET",
	"TRUE", "FALSE",
]

# Token types allowed as segments inside a dotted member/enum path (reference memberTokenTypes).
const MEMBER_TOKENS := [
	"IDENT", "SOURCE_REF", "OUTPUT_REF", "VOL_REF", "GEO_REF", "MESH_REF",
	"XYZ_REF", "VEL_REF", "RGBA_REF",
	"LET", "RENDER", "TRUE", "FALSE", "IF", "ELIF", "ELSE",
	"BREAK", "CONTINUE", "RETURN", "WRITE", "WRITE3D", "SUBCHAIN",
]

# Token types usable as a namespace identifier in a search directive (reference namespaceTokenTypes).
const NAMESPACE_TOKENS := [
	"IDENT", "RENDER", "WRITE", "WRITE3D", "TRUE", "FALSE",
	"IF", "ELIF", "ELSE", "BREAK", "CONTINUE", "RETURN",
]

var tokens: Array
var current: int
var _err: bool
var options: Dictionary = {}
var strict_subchain_arguments: bool = false
var programSearchOrder            # null until a search directive is parsed
var programSeed                   # null until a seed directive is parsed: {value, loc}
var programShaders                # null until a shaders directive is parsed
var programGamut                  # null until a gamut directive is parsed: {value, loc}
var programMigration              # null until a migration directive is parsed: {value, loc}
var programNamespace: Dictionary  # {imports:[], default:null}
var last_diagnostic = null
var last_error: String = ""

static var _last_diagnostic = null
static var _last_error: String = ""

static func get_last_diagnostic():
	return _last_diagnostic

static func get_last_error() -> String:
	return _last_error

# ---------------------------------------------------------------- entry

func parse_tokens(toks: Array, opts: Dictionary = {}) -> Dictionary:
	tokens = toks
	options = opts
	strict_subchain_arguments = opts.get("subchainArguments") == "strict"
	current = 0
	_err = false
	last_diagnostic = null
	last_error = ""
	_last_diagnostic = null
	_last_error = ""
	programSearchOrder = null
	programSeed = null
	programShaders = null
	programGamut = null
	programMigration = null
	programNamespace = {"imports": [], "default": null}
	if not _normalize_tokens():
		return {}
	return _parse_program()

# ---------------------------------------------------------------- token cursor

static func _get_token_prop(tok, prop: String, default_val = null):
	if tok == null:
		return default_val
	if typeof(tok) == TYPE_DICTIONARY:
		return tok.get(prop, default_val)
	if prop in tok:
		return tok.get(prop)
	return default_val

func _peek():
	return tokens[current] if current < tokens.size() else tokens[tokens.size() - 1]

func _advance():
	if current >= tokens.size():
		return tokens[tokens.size() - 1]
	var t = tokens[current]
	current += 1
	return t

static func _is_text(value) -> bool:
	return typeof(value) == TYPE_STRING or typeof(value) == TYPE_STRING_NAME

func _normalize_tokens() -> bool:
	for i in tokens.size():
		var tok = tokens[i]
		if typeof(tok) != TYPE_DICTIONARY and typeof(tok) != TYPE_OBJECT:
			_record_diagnostic("P001", "Invalid token at index %d" % i, null)
			return false
		var tok_type = _get_token_prop(tok, "type", null)
		if not _is_text(tok_type):
			_record_diagnostic("P001", "Invalid token at index %d" % i, null)
			return false
		var lexeme = _get_token_prop(tok, "lexeme", null)
		var lexeme_valid := _is_text(lexeme)
		if String(tok_type) == "EOF":
			lexeme_valid = (lexeme == null or _is_text(lexeme))
		var line = _get_token_prop(tok, "line", null)
		var col = _get_token_prop(tok, "col", null)
		if lexeme_valid and (line == null or typeof(line) == TYPE_INT or typeof(line) == TYPE_FLOAT) \
			and (col == null or typeof(col) == TYPE_INT or typeof(col) == TYPE_FLOAT):
			continue
		_record_diagnostic("P001", "Invalid token at index %d" % i, null)
		return false
	if tokens.is_empty():
		tokens.append(Token.new("EOF", "", 1, 1))
	elif String(_get_token_prop(tokens[tokens.size() - 1], "type", "")) != "EOF":
		var last = tokens[tokens.size() - 1]
		var last_line = _get_token_prop(last, "line", null)
		var last_col = _get_token_prop(last, "col", null)
		tokens.append(Token.new("EOF", "", int(last_line) if last_line != null else 1, int(last_col) if last_col != null else 1))
	return true

func _type_at(i: int) -> String:
	return _get_token_prop(tokens[i], "type", "") if (i >= 0 and i < tokens.size()) else ""

func _tok(i: int):
	return tokens[i] if (i >= 0 and i < tokens.size()) else null

# A node's source location: each of the token's coordinates that it has, as the
# reference's {line, col} object serializes when a coordinate is undefined.
static func _node_loc(token) -> Dictionary:
	var loc := {}
	for prop in ["line", "col"]:
		var value = _get_token_prop(token, prop, null)
		if typeof(value) == TYPE_INT or typeof(value) == TYPE_FLOAT:
			loc[prop] = int(value)
	return loc

static func _loc_of(node):
	if node is Dictionary and node.get("loc") is Dictionary:
		return node.get("loc")
	return {}

static func _format_coords(token) -> String:
	var t_line = _get_token_prop(token, "line", null)
	var t_col = _get_token_prop(token, "col", null)
	var is_int_line: bool = typeof(t_line) == TYPE_INT or (typeof(t_line) == TYPE_FLOAT and floor(t_line) == t_line and not is_nan(t_line) and not is_inf(t_line))
	var is_int_col: bool = typeof(t_col) == TYPE_INT or (typeof(t_col) == TYPE_FLOAT and floor(t_col) == t_col and not is_nan(t_col) and not is_inf(t_col))
	var l_str := str(int(t_line)) if is_int_line else (str(t_line) if t_line != null else "undefined")
	var c_str := str(int(t_col)) if is_int_col else (str(t_col) if t_col != null else "undefined")
	return "at line %s col %s" % [l_str, c_str]

func _record_diagnostic(code: String, msg: String, token, severity_override = null) -> void:
	var position = null
	if token != null:
		if typeof(token) == TYPE_DICTIONARY:
			position = token.get("position", null)
		elif "position" in token:
			position = token.position

	var has_position: bool = false
	if position is Dictionary:
		var p_line = position.get("line")
		var p_col = position.get("column")
		var p_start = position.get("start")
		var p_end = position.get("end")
		var is_int_pline: bool = typeof(p_line) == TYPE_INT or (typeof(p_line) == TYPE_FLOAT and floor(p_line) == p_line and not is_nan(p_line) and not is_inf(p_line))
		var is_int_pcol: bool = typeof(p_col) == TYPE_INT or (typeof(p_col) == TYPE_FLOAT and floor(p_col) == p_col and not is_nan(p_col) and not is_inf(p_col))
		var is_int_pstart: bool = typeof(p_start) == TYPE_INT or (typeof(p_start) == TYPE_FLOAT and floor(p_start) == p_start and not is_nan(p_start) and not is_inf(p_start))
		var is_int_pend: bool = typeof(p_end) == TYPE_INT or (typeof(p_end) == TYPE_FLOAT and floor(p_end) == p_end and not is_nan(p_end) and not is_inf(p_end))
		if is_int_pline and p_line > 0 and is_int_pcol and p_col > 0 and is_int_pstart and p_start >= 0 and is_int_pend and p_end >= p_start:
			has_position = true

	var t_line = _get_token_prop(token, "line", null)
	var t_col = _get_token_prop(token, "col", null)
	var is_int_tline: bool = typeof(t_line) == TYPE_INT or (typeof(t_line) == TYPE_FLOAT and floor(t_line) == t_line and not is_nan(t_line) and not is_inf(t_line))
	var is_int_tcol: bool = typeof(t_col) == TYPE_INT or (typeof(t_col) == TYPE_FLOAT and floor(t_col) == t_col and not is_nan(t_col) and not is_inf(t_col))
	var has_location: bool = is_int_tline and t_line > 0 and is_int_tcol and t_col > 0

	var loc = null
	var span = null
	if has_position:
		loc = {"line": int(position["line"]), "column": int(position["column"])}
		span = {"start": int(position["start"]), "end": int(position["end"])}
	elif has_location:
		loc = {"line": int(t_line), "column": int(t_col)}

	var sev = severity_override if severity_override != null else Diagnostics.severity(code)
	var diag := {
		"code": code,
		"stage": Diagnostics.stage(code),
		"severity": sev,
		"message": msg,
		"location": loc,
		"span": span,
	}
	if last_diagnostic == null:
		last_diagnostic = diag
		last_error = msg
		_last_diagnostic = diag
		_last_error = msg
	_fail(msg)

func _expect(type: String, msg: String):
	var token = _peek()
	var t_type: String = _get_token_prop(token, "type", "")
	if t_type == type:
		return _advance()
	var code := "P002" if type == "RPAREN" else "P001"
	var err_msg := "%s %s" % [msg, _format_coords(token)]
	_record_diagnostic(code, err_msg, token)
	return token

func _fail(msg: String) -> void:
	if not _err:
		push_error("ParseError: " + msg)
	_err = true

# Collect and consume any pending COMMENT tokens; returns their lexemes.
func _collect_comments() -> Array:
	var comments: Array = []
	while _peek().type == "COMMENT":
		comments.append(_advance().lexeme)
	return comments

# ---------------------------------------------------------------- value-call transforms

# osc(type, min?, max?, speed?, offset?, seed?) -> Oscillator node.
func _transform_osc(call: Dictionary, name_token) -> Dictionary:
	var args: Array = call.get("args", []) if call.get("args") is Array else []
	var kwargs: Dictionary = call.get("kwargs", {})
	var param_order := ["type", "min", "max", "speed", "offset", "seed"]
	var valid_params := param_order
	var defaults := {
		"type": {"type": "Ident", "name": "sine"},
		"min": {"type": "Number", "value": 0},
		"max": {"type": "Number", "value": 1},
		"speed": {"type": "Number", "value": 1},
		"offset": {"type": "Number", "value": 0},
		"seed": {"type": "Number", "value": 1},
	}
	for key in kwargs.keys():
		if not valid_params.has(key):
			var msg := "osc() unknown parameter '%s' %s. Valid: %s" % [key, _format_coords(name_token), ", ".join(param_order)]
			_record_diagnostic("P003", msg, name_token)
			return {}
	var resolved := {}
	for i in range(param_order.size()):
		var pname: String = param_order[i]
		if kwargs.has(pname):
			resolved[pname] = kwargs[pname]
		elif i < args.size():
			resolved[pname] = args[i]
		elif defaults.has(pname):
			resolved[pname] = defaults[pname]
	return {
		"type": "Oscillator",
		"oscType": resolved.get("type"),
		"min": resolved.get("min"),
		"max": resolved.get("max"),
		"speed": resolved.get("speed"),
		"offset": resolved.get("offset"),
		"seed": resolved.get("seed"),
		"loc": {"line": _get_token_prop(name_token, "line"), "col": _get_token_prop(name_token, "col")},
	}

# midi(channel?, mode?, min?, max?, sensitivity?, name:?, id:?, cc:?, nrpn:?, zone:?, members:?)
func _transform_midi(call: Dictionary, name_token) -> Dictionary:
	var args: Array = call.get("args", []) if call.get("args") is Array else []
	var kwargs: Dictionary = call.get("kwargs", {})
	var param_order := ["channel", "mode", "min", "max", "sensitivity"]
	var keyword_only_params := ["name", "id", "cc", "nrpn", "zone", "members"]
	var valid_params := param_order + keyword_only_params
	if args.size() > param_order.size():
		var msg := "midi() name, id, cc, nrpn, zone and members are keyword-only %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	for key in kwargs.keys():
		if not valid_params.has(key):
			var msg := "midi() unknown parameter '%s' %s. Valid: %s" % [key, _format_coords(name_token), ", ".join(valid_params)]
			_record_diagnostic("P003", msg, name_token)
			return {}
	var defaults := {
		"mode": {"type": "Ident", "name": "velocity"},
		"min": {"type": "Number", "value": 0},
		"max": {"type": "Number", "value": 1},
		"sensitivity": {"type": "Number", "value": 1},
	}
	var resolved := {}
	var pos_cursor := 0
	for i in range(param_order.size()):
		var pname: String = param_order[i]
		if kwargs.has(pname):
			resolved[pname] = kwargs[pname]
		elif pos_cursor < args.size():
			resolved[pname] = args[pos_cursor]
			pos_cursor += 1
		elif defaults.has(pname):
			resolved[pname] = defaults[pname]
	if pos_cursor < args.size():
		var msg := "midi() has an excess positional argument %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	if not resolved.has("channel") and not kwargs.has("zone"):
		var msg := "midi() requires 'channel' or 'zone' argument %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	if resolved.has("channel") and kwargs.has("zone"):
		var msg := "midi() 'channel' and 'zone' are mutually exclusive %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	if kwargs.has("members") and not kwargs.has("zone"):
		var msg := "midi() 'members' requires 'zone' %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	if kwargs.has("id") and not kwargs.has("name"):
		var msg := "midi() 'id' requires readable 'name' %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	for pname in ["name", "id"]:
		if not kwargs.has(pname):
			continue
		var value = kwargs[pname]
		if not (value is Dictionary) or value.get("type") != "String":
			var msg := "midi() '%s' requires a quoted string %s" % [pname, _format_coords(name_token)]
			_record_diagnostic("P003", msg, name_token)
			return {}
		elif str(value.get("value", "")).is_empty():
			var msg := "midi() '%s' must not be empty %s" % [pname, _format_coords(name_token)]
			_record_diagnostic("P003", msg, name_token)
			return {}
	var node := {
		"type": "Midi",
		"mode": resolved.get("mode"),
		"min": resolved.get("min"),
		"max": resolved.get("max"),
		"sensitivity": resolved.get("sensitivity"),
		"loc": {"line": _get_token_prop(name_token, "line"), "col": _get_token_prop(name_token, "col")},
	}
	if resolved.has("channel"):
		node["channel"] = resolved["channel"]
	for pname in keyword_only_params:
		if kwargs.has(pname):
			node[pname] = kwargs[pname]
	return node

# audio(band, min?, max?, channel:?, name:?, id:?) -> Audio node.
func _transform_audio(call: Dictionary, name_token) -> Dictionary:
	var args: Array = call.get("args", []) if call.get("args") is Array else []
	var kwargs: Dictionary = call.get("kwargs", {})
	var param_order := ["band", "min", "max"]
	var keyword_only_params := ["channel", "name", "id"]
	var valid_params := param_order + keyword_only_params
	if args.size() > param_order.size():
		var msg := "audio() channel, name and id are keyword-only %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	for key in kwargs.keys():
		if not valid_params.has(key):
			var msg := "audio() unknown parameter '%s' %s. Valid: %s" % [key, _format_coords(name_token), ", ".join(valid_params)]
			_record_diagnostic("P003", msg, name_token)
			return {}
	var defaults := {
		"min": {"type": "Number", "value": 0},
		"max": {"type": "Number", "value": 1},
	}
	var resolved := {}
	var pos_cursor := 0
	for i in range(param_order.size()):
		var pname: String = param_order[i]
		if kwargs.has(pname):
			resolved[pname] = kwargs[pname]
		elif pos_cursor < args.size():
			resolved[pname] = args[pos_cursor]
			pos_cursor += 1
		elif defaults.has(pname):
			resolved[pname] = defaults[pname]
	if pos_cursor < args.size():
		var msg := "audio() has an excess positional argument %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	if not resolved.has("band") or resolved.get("band") == null:
		var msg := "audio() requires 'band' argument %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	if kwargs.has("id") and not kwargs.has("name"):
		var msg := "audio() 'id' requires readable 'name' %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	if kwargs.has("name") and not kwargs.has("channel"):
		var msg := "audio() selected device requires both 'name' and 'channel' %s" % [_format_coords(name_token)]
		_record_diagnostic("P003", msg, name_token)
		return {}
	for pname in ["name", "id"]:
		if not kwargs.has(pname):
			continue
		var value = kwargs[pname]
		if not (value is Dictionary) or value.get("type") != "String":
			var msg := "audio() '%s' requires a quoted string %s" % [pname, _format_coords(name_token)]
			_record_diagnostic("P003", msg, name_token)
			return {}
		elif str(value.get("value", "")).is_empty():
			var msg := "audio() '%s' must not be empty %s" % [pname, _format_coords(name_token)]
			_record_diagnostic("P003", msg, name_token)
			return {}
	var node := {
		"type": "Audio",
		"band": resolved.get("band"),
		"min": resolved.get("min"),
		"max": resolved.get("max"),
		"loc": {"line": _get_token_prop(name_token, "line"), "col": _get_token_prop(name_token, "col")},
	}
	for pname in keyword_only_params:
		if kwargs.has(pname):
			node[pname] = kwargs[pname]
	return node

# from(namespace, call) -> the inner call with a namespace override.
func _transform_from(call: Dictionary, name_token):
	var kwargs: Dictionary = call.get("kwargs", {})
	if not kwargs.is_empty():
		var msg := "'from' does not support named arguments %s" % [_format_coords(name_token)]
		_record_diagnostic("P007", msg, name_token)
		return call
	var args: Array = call.get("args", []) if call.get("args") is Array else []
	if args.size() != 2:
		var msg := "'from' requires exactly two arguments (namespace, call) %s" % [_format_coords(name_token)]
		_record_diagnostic("P007", msg, name_token)
		return call
	var namespace_arg = args[0]
	var target_arg = args[1]
	if namespace_arg == null or (namespace_arg.get("type") != "Ident" and namespace_arg.get("type") != "Member"):
		var msg := "'from' namespace argument must be an identifier %s" % [_format_coords(name_token)]
		_record_diagnostic("P007", msg, name_token)
		return call
	var namespace_name = ".".join(namespace_arg.get("path")) if namespace_arg.get("type") == "Member" else namespace_arg.get("name")
	if namespace_name == null or namespace_name == "":
		var msg := "'from' namespace argument must be non-empty %s" % [_format_coords(name_token)]
		_record_diagnostic("P007", msg, name_token)
		return call
	var target_call = null
	if target_arg != null and target_arg.get("type") == "Call":
		target_call = target_arg
	elif target_arg != null and target_arg.get("type") == "Chain" and target_arg.get("chain") is Array and target_arg.get("chain").size() == 1:
		var head = target_arg.get("chain")[0]
		if head != null and head.get("type") == "Call":
			target_call = head
	if target_call == null:
		var msg := "'from' second argument must be a call expression %s" % [_format_coords(name_token)]
		_record_diagnostic("P007", msg, name_token)
		return call
	var replacement: Dictionary = target_call.duplicate()
	replacement["args"] = (target_call.get("args").duplicate() if target_call.get("args") is Array else [])
	if target_call.has("kwargs"):
		replacement["kwargs"] = target_call.get("kwargs").duplicate()
	replacement["namespace"] = {
		"name": namespace_name,
		"path": [namespace_name],
		"explicit": true,
		"source": "from",
		"resolved": namespace_name,
		"searchOrder": [namespace_name],
		"fromOverride": true,
	}
	return replacement

# Lookahead: does a DOT-chain of member segments starting at `index` end at a call (LPAREN)?
func _has_call_after_dot(index: int) -> bool:
	var i := index + 1
	if _type_at(i) != "DOT":
		return false
	while _type_at(i) == "DOT":
		var seg = _tok(i + 1)
		if seg == null or not MEMBER_TOKENS.has(seg.type):
			return false
		i += 2
	return _type_at(i) == "LPAREN"

func _parse_render_directive() -> Dictionary:
	_advance()
	_expect("LPAREN", "Expect '('")
	if _err:
		return {}
	if _peek().type != "OUTPUT_REF":
		var t = _peek()
		_record_diagnostic("P005", "Expected output reference in render()", t)
		return {}
	var out := {"type": "OutputRef", "name": _advance().lexeme}
	_expect("RPAREN", "Expect ')'")
	return out

# ---------------------------------------------------------------- program

func _parse_program() -> Dictionary:
	var plans: Array = []
	var vars: Array = []
	var render = null
	var trailing_comments: Array = []
	var gamut_comments: Array = []
	var camera_statements: Array = []

	while _peek().type != "EOF" and not _err:
		if _peek().type == "SEMICOLON":
			_advance(); continue
		var leading_comments := _collect_comments()
		if _peek().type == "EOF":
			if leading_comments.size() > 0:
				trailing_comments.append_array(leading_comments)
			break
		if _is_seed_directive_start():
			_parse_seed_directive(plans.size() > 0 or vars.size() > 0 or camera_statements.size() > 0 or render != null)
			if _err:
				break
			continue
		if _is_gamut_directive_start():
			_parse_gamut_directive(plans.size() > 0 or vars.size() > 0 or camera_statements.size() > 0 or render != null)
			if _err:
				break
			gamut_comments = leading_comments
			continue
		if _is_migration_directive_start():
			_parse_migration_directive(plans.size() > 0 or vars.size() > 0 or camera_statements.size() > 0 or render != null)
			if _err:
				break
			continue
		if _is_shaders_directive_start():
			var sh_t = _peek()
			if programShaders != null:
				_record_diagnostic("P014", "Only one 'shaders' directive is allowed per program %s" % [_format_coords(sh_t)], sh_t)
				break
			if plans.size() or vars.size() or render:
				_record_diagnostic("P014", "'shaders' directive must appear before other statements %s" % [_format_coords(sh_t)], sh_t)
				break
			if programSearchOrder == null:
				_record_diagnostic("P014", "'shaders' directive must follow the search directive %s" % [_format_coords(sh_t)], sh_t)
				break
			_parse_shaders_directive()
			if _err:
				break
			continue
		if _peek().type == "SEARCH":
			if plans.size() or vars.size() or render:
				var t = _peek()
				var msg := "'search' directive must appear before other statements %s" % [_format_coords(t)]
				_record_diagnostic("P004", msg, t)
				break
			_parse_search_directive()
			continue
		if _peek().type == "RENDER":
			if render:
				var t = _peek()
				var msg := "Duplicate render() directive %s" % [_format_coords(t)]
				_record_diagnostic("P005", msg, t)
				break
			render = _parse_render_directive()
			if _err:
				break
			while _peek().type == "SEMICOLON":
				_advance()
			if leading_comments.size() > 0 and render:
				render["leadingComments"] = leading_comments
			var trailing := _collect_comments()
			if trailing.size() > 0:
				trailing_comments.append_array(trailing)
			break
		var stmt = _parse_statement()
		if leading_comments.size() > 0 and stmt:
			stmt["leadingComments"] = leading_comments
		if stmt != null and stmt is Dictionary:
			if stmt.get("type") == "VarAssign":
				# Statement order: the number of plans written before this
				# let. The validator declares lets in this order; the parity
				# dumps strip the key (the reference stores it non-enumerable).
				stmt["planIndex"] = plans.size()
				vars.push_back(stmt)
			elif _is_program_camera_statement(stmt):
				# A camera(...) call with no write() declares the program camera and draws
				# nothing (reference parser.js appendStatement). It is kept beside the
				# plans, so a plan position counts only statements that draw. The parity
				# dumps strip planIndex and varsBefore (the reference stores them
				# non-enumerable).
				stmt["planIndex"] = plans.size()
				stmt["varsBefore"] = vars.size()
				camera_statements.push_back(stmt)
			else:
				plans.push_back(stmt)
		while _peek().type == "SEMICOLON":
			_advance()

	if not _err and _is_seed_directive_start():
		_parse_seed_directive(true)
	if not _err and _is_shaders_directive_start():
		var late_sh = _peek()
		_record_diagnostic("P014", "'shaders' directive must appear before other statements %s" % [_format_coords(late_sh)], late_sh)

	if not _err:
		var eof = _expect("EOF", "Expected end of input")
		if programSearchOrder == null or programSearchOrder.size() == 0:
			var msg := "Missing required 'search' directive. Every program must start with 'search <namespace>, ...' to specify namespace search order."
			_record_diagnostic("P004", msg, eof)

	var program := {"type": "Program", "plans": plans, "render": render}
	if programSeed != null:
		program["seed"] = programSeed
	if programGamut != null:
		program["gamut"] = programGamut
		if not gamut_comments.is_empty():
			program["directiveComments"] = {"gamut": gamut_comments}
	if programMigration != null:
		program["migration"] = programMigration
	if programShaders != null:
		program["shaders"] = programShaders
	if vars.size():
		program["vars"] = vars
	if camera_statements.size():
		program["cameraStatements"] = camera_statements
	if trailing_comments.size():
		program["trailingComments"] = trailing_comments

	var search_order: Array = programSearchOrder.duplicate() if programSearchOrder != null else []
	program["namespace"] = {
		"imports": programNamespace["imports"],
		"default": programNamespace["default"],
		"searchOrder": search_order,
	}.duplicate(true)
	return program

# A program statement that is a single camera(...) call with no write(): the program camera
# (reference parser.js isProgramCameraStatement). A camera(...) chain with a write() stays an
# ordinary chain.
static func _is_program_camera_statement(stmt: Dictionary) -> bool:
	var chain = stmt.get("chain")
	return chain is Array and chain.size() == 1 and chain[0] is Dictionary \
		and chain[0].get("type") == "Call" and chain[0].get("name") == "camera" \
		and stmt.get("write") == null and stmt.get("write3d") == null

# `seed` begins the seed directive only where a statement could not begin
# (reference parser.js isSeedDirectiveStart).
func _is_seed_directive_start() -> bool:
	var tok = _peek()
	if _get_token_prop(tok, "type", "") != "IDENT" or str(_get_token_prop(tok, "lexeme", "")) != "seed":
		return false
	var next_type := _type_at(current + 1)
	return next_type != "LPAREN" and next_type != "DOT"

# seed <uint32>: the program's seed, 0 to 4294967295
# (reference parser.js parseSeedDirective, P011).
func _parse_seed_directive(has_body_statements: bool) -> void:
	var kw = _advance()  # consume 'seed'
	if programSeed != null:
		_record_diagnostic("P011", "Only one seed directive is allowed per program %s" % [_format_coords(kw)], kw)
		return
	if has_body_statements:
		_record_diagnostic("P011", "'seed' directive must appear before other statements %s" % [_format_coords(kw)], kw)
		return
	if programSearchOrder == null:
		_record_diagnostic("P011", "'seed' directive must follow the search directive %s" % [_format_coords(kw)], kw)
		return
	var value_token = _peek()
	var lexeme := str(_get_token_prop(value_token, "lexeme", ""))
	var digits := lexeme.length() > 0
	for ch in lexeme:
		if ch < "0" or ch > "9":
			digits = false
	var significant := lexeme.lstrip("0")
	var parsed_val := 0 if significant.is_empty() else (int(significant) if significant.length() <= 10 else -1)
	if str(_get_token_prop(value_token, "type", "")) != "NUMBER" or not digits \
			or parsed_val < 0 or parsed_val > 4294967295:
		_record_diagnostic("P011", "The seed must be a whole number from 0 to 4294967295 %s" % [_format_coords(value_token)], value_token)
		return
	_advance()
	programSeed = {"value": parsed_val, "loc": {"line": _get_token_prop(kw, "line"), "col": _get_token_prop(kw, "col")}}
	while _peek().type == "SEMICOLON":
		_advance()

# Leave calls and member expressions named gamut to the statement parser.
func _is_gamut_directive_start() -> bool:
	var tok = _peek()
	if _get_token_prop(tok, "type", "") != "IDENT" or _get_token_prop(tok, "lexeme", "") != "gamut":
		return false
	var next_type := _type_at(current + 1)
	return next_type != "LPAREN" and next_type != "DOT"

func _parse_gamut_directive(has_body_statements: bool) -> void:
	var kw = _advance()
	if programGamut != null:
		_record_diagnostic("P012", "Only one gamut directive is allowed per program %s" % [_format_coords(kw)], kw)
		return
	if has_body_statements:
		_record_diagnostic("P012", "'gamut' directive must appear before other statements %s" % [_format_coords(kw)], kw)
		return
	if programSearchOrder == null:
		_record_diagnostic("P012", "'gamut' directive must follow the search directive %s" % [_format_coords(kw)], kw)
		return
	var value_token = _peek()
	if _get_token_prop(value_token, "type", "") != "IDENT" or _get_token_prop(value_token, "lexeme", "") != "p3":
		_record_diagnostic("P012", "The gamut must be p3 %s" % [_format_coords(value_token)], value_token)
		return
	_advance()
	programGamut = {"value": "p3", "loc": {"line": _get_token_prop(kw, "line"), "col": _get_token_prop(kw, "col")}}
	while _peek().type == "SEMICOLON":
		_advance()

# `migration` begins the migration directive only where a statement could not begin
# (reference parser.js isMigrationDirectiveStart).
func _is_migration_directive_start() -> bool:
	var tok = _peek()
	if _get_token_prop(tok, "type", "") != "IDENT" or str(_get_token_prop(tok, "lexeme", "")) != "migration":
		return false
	var next_type := _type_at(current + 1)
	return next_type != "LPAREN" and next_type != "DOT"

# migration <revision>: the forward migration revision the program is at, 1 to 4294967295
# (reference parser.js parseMigrationDirective, P013).
func _parse_migration_directive(has_body_statements: bool) -> void:
	var kw = _advance()  # consume 'migration'
	if programMigration != null:
		_record_diagnostic("P013", "Only one migration directive is allowed per program %s" % [_format_coords(kw)], kw)
		return
	if has_body_statements:
		_record_diagnostic("P013", "'migration' directive must appear before other statements %s" % [_format_coords(kw)], kw)
		return
	if programSearchOrder == null:
		_record_diagnostic("P013", "'migration' directive must follow the search directive %s" % [_format_coords(kw)], kw)
		return
	var value_token = _peek()
	var lexeme := str(_get_token_prop(value_token, "lexeme", ""))
	var digits := lexeme.length() > 0
	for ch in lexeme:
		if ch < "0" or ch > "9":
			digits = false
	# Leading zeros do not change the value (the reference reads it with Number()).
	var significant := lexeme.lstrip("0")
	if str(_get_token_prop(value_token, "type", "")) != "NUMBER" or not digits \
			or significant.length() > 10 or int(lexeme) < 1 or int(lexeme) > 4294967295:
		_record_diagnostic("P013", "The migration revision must be a whole number from 1 to 4294967295 %s" % [_format_coords(value_token)], value_token)
		return
	_advance()
	programMigration = {"value": int(significant), "loc": {"line": _get_token_prop(kw, "line"), "col": _get_token_prop(kw, "col")}}
	while _peek().type == "SEMICOLON":
		_advance()

func _is_shaders_directive_start() -> bool:
	var tok = _peek()
	if _get_token_prop(tok, "type", "") != "IDENT" or str(_get_token_prop(tok, "lexeme", "")) != "shaders":
		return false
	var next_type := _type_at(current + 1)
	if next_type == "LPAREN" or next_type == "DOT":
		return false
	return true

static func _tokens_adjacent_same_line(prev_tok, next_tok) -> bool:
	var p_line = _get_token_prop(prev_tok, "line", null)
	var n_line = _get_token_prop(next_tok, "line", null)
	if p_line == null or n_line == null or int(p_line) != int(n_line):
		return false
	var p_col = _get_token_prop(prev_tok, "col", null)
	var n_col = _get_token_prop(next_tok, "col", null)
	var p_lex := str(_get_token_prop(prev_tok, "lexeme", ""))
	if p_col == null or n_col == null:
		return false
	return int(p_col) + p_lex.length() == int(n_col)

func _parse_shaders_directive() -> void:
	var kw = _advance()  # consume 'shaders'
	if programShaders != null:
		_record_diagnostic("P014", "Only one 'shaders' directive is allowed per program %s" % [_format_coords(kw)], kw)
		return
	var kw_line = _get_token_prop(kw, "line", null)
	var first = _peek()
	var first_type: String = str(_get_token_prop(first, "type", ""))
	var first_line = _get_token_prop(first, "line", null)
	if first_type == "EOF" or first_type == "SEMICOLON" or (kw_line != null and first_line != null and int(first_line) != int(kw_line)):
		_record_diagnostic("P014", "Expected shaders edition version on same line as 'shaders' %s" % [_format_coords(first)], first)
		return
	if first_type != "NUMBER":
		_record_diagnostic("P014", "Expected numeric shaders version after 'shaders' %s" % [_format_coords(first)], first)
		return
	var prev_tok = _advance()
	var raw := str(_get_token_prop(prev_tok, "lexeme", ""))
	while true:
		var nxt = _peek()
		var nxt_type: String = str(_get_token_prop(nxt, "type", ""))
		var nxt_lex: String = str(_get_token_prop(nxt, "lexeme", ""))
		if nxt_type == "DOT":
			if not _tokens_adjacent_same_line(prev_tok, nxt):
				_record_diagnostic("P014", "Unexpected whitespace in shaders version %s" % [_format_coords(nxt)], nxt)
				return
			_advance()
			var seg_tok = _peek()
			if str(_get_token_prop(seg_tok, "type", "")) != "NUMBER" or not _tokens_adjacent_same_line(nxt, seg_tok):
				_record_diagnostic("P014", "Malformed shaders version segment %s" % [_format_coords(seg_tok)], seg_tok)
				return
			prev_tok = _advance()
			raw += "." + str(_get_token_prop(prev_tok, "lexeme", ""))
		elif nxt_type == "NUMBER" and nxt_lex.begins_with("."):
			if not _tokens_adjacent_same_line(prev_tok, nxt):
				_record_diagnostic("P014", "Unexpected whitespace in shaders version %s" % [_format_coords(nxt)], nxt)
				return
			prev_tok = _advance()
			raw += nxt_lex
		else:
			break
	# Reject unexpected trailing tokens on the same line (except semicolon/comment/EOF).
	var after = _peek()
	var after_type: String = str(_get_token_prop(after, "type", ""))
	var after_line = _get_token_prop(after, "line", null)
	if after_type != "EOF" and after_type != "SEMICOLON" and after_type != "COMMENT" and kw_line != null and after_line != null and int(after_line) == int(kw_line):
		_record_diagnostic("P014", "Unexpected token '%s' after shaders version %s" % [str(_get_token_prop(after, "lexeme", "")), _format_coords(after)], after)
		return
	var parsed := ShadersPragma.parse_shaders_edition(raw)
	if not parsed.get("ok", false):
		_record_diagnostic("P014", "%s %s" % [str(parsed.get("error", "Invalid shaders directive")), _format_coords(first)], first)
		return
	var entry := {
		"raw": parsed["raw"],
		"major": parsed["major"],
		"precision": parsed["precision"],
		"cdnPrefix": parsed["cdnPrefix"],
	}
	if parsed.has("minor"):
		entry["minor"] = parsed["minor"]
	if parsed.has("patch"):
		entry["patch"] = parsed["patch"]
	programShaders = entry

func _parse_search_directive() -> void:
	if programSearchOrder != null:
		var t = _peek()
		var msg := "Only one search directive is allowed per program %s" % [_format_coords(t)]
		_record_diagnostic("P004", msg, t)
		return
	_advance()  # consume 'search'
	var namespaces: Array = []
	var first = _peek()
	if not NAMESPACE_TOKENS.has(first.type):
		var msg := "Expected namespace identifier after search %s" % [_format_coords(first)]
		_record_diagnostic("P004", msg, first)
		return
	_advance()
	_validate_namespace(first)
	if _err:
		return
	namespaces.push_back(first.lexeme)
	while _peek().type == "COMMA" and not _err:
		_advance()
		var ns_token = _peek()
		if not NAMESPACE_TOKENS.has(ns_token.type):
			var msg := "Expected namespace identifier after comma %s" % [_format_coords(ns_token)]
			_record_diagnostic("P004", msg, ns_token)
			return
		_advance()
		_validate_namespace(ns_token)
		if _err:
			return
		namespaces.push_back(ns_token.lexeme)
	programSearchOrder = namespaces
	var imports: Array = []
	for nm in namespaces:
		imports.push_back({"name": nm, "source": "search", "explicit": true})
	programNamespace["imports"] = imports
	programNamespace["default"] = {"name": namespaces[0], "source": "search", "explicit": true}
	while _peek().type == "SEMICOLON":
		_advance()

func _validate_namespace(token) -> void:
	var ns: String = token.lexeme
	if not Tags.is_valid_namespace(ns):
		var msg := "Invalid namespace '%s' %s. Valid namespaces: %s" % [ns, _format_coords(token), ", ".join(Tags.VALID_NAMESPACES)]
		_record_diagnostic("P004", msg, token)

func _parse_block() -> Array:
	_expect("LBRACE", "Expect '{'")
	var body: Array = []
	while true:
		if _err:
			break
		# Comments attach to the next statement, as at top level.
		var leading_comments := _collect_comments()
		if _peek().type == "RBRACE":
			# Comments before '}' have no statement. The reference keeps them
			# on the block as a non-enumerable trailingComments list (unparse
			# only); nothing in this port consumes them, so they are dropped.
			break
		var stmt = _parse_statement()
		if leading_comments.size() > 0 and stmt:
			stmt["leadingComments"] = leading_comments
		body.push_back(stmt)
		while _peek().type == "SEMICOLON":
			_advance()
	_expect("RBRACE", "Expect '}'")
	return body

func _parse_statement():
	if _err:
		return null
	if _peek().type == "SEARCH":
		var t = _peek()
		var msg := "'search' directive is only allowed at the start of the program %s" % [_format_coords(t)]
		_record_diagnostic("P004", msg, t)
		return null
	if _peek().type == "LET":
		_advance()
		var name = _expect("IDENT", "Expected identifier").lexeme
		_expect("EQUAL", "Expect '='")
		if not EXPR_START.has(_peek().type):
			var t = _peek()
			var msg := "Expected expression after '=' %s" % [_format_coords(t)]
			_record_diagnostic("P001", msg, t)
			return null
		var expr = _parse_additive()
		return {"type": "VarAssign", "name": name, "expr": expr}

	match _peek().type:
		"IF":
			_advance()
			_expect("LPAREN", "Expect '('")
			var condition = _parse_additive()
			_expect("RPAREN", "Expect ')'")
			var then_block = _parse_block()
			var elif_list: Array = []
			while _peek().type == "ELIF":
				_advance()
				_expect("LPAREN", "Expect '('")
				var ec = _parse_additive()
				_expect("RPAREN", "Expect ')'")
				var body = _parse_block()
				elif_list.push_back({"condition": ec, "then": body})
			var else_branch = null
			if _peek().type == "ELSE":
				_advance()
				else_branch = _parse_block()
			return {"type": "IfStmt", "condition": condition, "then": then_block, "elif": elif_list, "else": else_branch}
		"BREAK":
			_advance()
			return {"type": "Break"}
		"CONTINUE":
			_advance()
			return {"type": "Continue"}
		"RETURN":
			_advance()
			if EXPR_START.has(_peek().type):
				var value = _parse_additive()
				return {"type": "Return", "value": value}
			return {"type": "Return"}

	var chain = _parse_chain()
	var write = null
	var write3d = null
	if chain.size() > 0:
		var last_node = chain[chain.size() - 1]
		if last_node.get("type") == "Write":
			write = last_node.get("surface")
		elif last_node.get("type") == "Write3D":
			write3d = {"tex3d": last_node.get("tex3d"), "geo": last_node.get("geo")}
	return {"chain": chain, "write": write, "write3d": write3d}

func _parse_chain(context: String = "statement") -> Array:
	var first_call = _parse_call()
	var calls: Array = [first_call]
	while not _err:
		var saved_pos := current
		var leading_comments := _collect_comments()
		if _peek().type != "DOT":
			current = saved_pos
			break
		_advance()  # consume '.'
		var post_dot_comments := _collect_comments()
		var all_comments: Array = []
		all_comments.append_array(leading_comments)
		all_comments.append_array(post_dot_comments)

		var next_type: String = _peek().type
		if next_type == "WRITE" or next_type == "WRITE3D":
			if context == "expression":
				var t = _peek()
				var msg := "'.write()' is only allowed in statement context %s" % [_format_coords(t)]
				_record_diagnostic("P005", msg, t)
				return calls
			var write_node = _parse_write_call()
			if _err:
				return calls
			if all_comments.size() > 0:
				write_node["leadingComments"] = all_comments
			calls.push_back(write_node)
			continue
		if next_type == "SUBCHAIN":
			var subchain_node = _parse_subchain_call()
			if _err:
				return calls
			if all_comments.size() > 0:
				subchain_node["leadingComments"] = all_comments
			calls.push_back(subchain_node)
			continue
		var call = _parse_call()
		if all_comments.size() > 0:
			call["leadingComments"] = all_comments
		calls.push_back(call)
	return calls

func _parse_write_call() -> Dictionary:
	var write_token = _peek()
	var token_type: String = _get_token_prop(write_token, "type", "")
	var token_line = _get_token_prop(write_token, "line", null)
	var token_col = _get_token_prop(write_token, "col", null)

	if token_type == "WRITE":
		_advance()  # consume 'write'
		_expect("LPAREN", "Expect '('")
		if _err:
			return {}
		var surface = null
		var pt: String = _peek().type
		if pt == "OUTPUT_REF":
			surface = {"type": "OutputRef", "name": _advance().lexeme}
		elif pt == "XYZ_REF":
			surface = {"type": "XyzRef", "name": _advance().lexeme}
		elif pt == "VEL_REF":
			surface = {"type": "VelRef", "name": _advance().lexeme}
		elif pt == "RGBA_REF":
			surface = {"type": "RgbaRef", "name": _advance().lexeme}
		elif pt == "MESH_REF":
			surface = {"type": "MeshRef", "name": _advance().lexeme}
		elif pt == "IDENT" and _peek().lexeme == "none":
			surface = {"type": "OutputRef", "name": _advance().lexeme}
		else:
			var t = _peek()
			var msg := "write() requires an explicit surface reference (e.g., o0, o1, xyz0, vel0, rgba0, mesh0, none) %s" % [_format_coords(t)]
			_record_diagnostic("P005", msg, t)
			return {}
		var element_id = _parse_write_id()
		_expect("RPAREN", "Expect ')'")
		if _err:
			return {}
		var node := {"type": "Write", "surface": surface, "loc": {"line": token_line, "col": token_col}}
		if element_id != null:
			node["_id"] = element_id
		return node
	elif token_type == "WRITE3D":
		_advance()  # consume 'write3d'
		_expect("LPAREN", "Expect '('")
		if _err:
			return {}
		var tex3d = null
		var pt: String = _peek().type
		if pt == "IDENT" or pt == "OUTPUT_REF" or pt == "VOL_REF":
			if pt == "OUTPUT_REF":
				tex3d = {"type": "OutputRef", "name": _advance().lexeme}
			elif pt == "VOL_REF":
				tex3d = {"type": "VolRef", "name": _advance().lexeme}
			else:
				tex3d = {"type": "Ident", "name": _advance().lexeme}
		else:
			var t = _peek()
			var msg := "Expected tex3d reference in write3d() %s" % [_format_coords(t)]
			_record_diagnostic("P005", msg, t)
			return {}
		_expect("COMMA", "Expect ',' between tex3d and geo in write3d()")
		if _err:
			return {}
		var geo = null
		var pt2: String = _peek().type
		if pt2 == "IDENT" or pt2 == "OUTPUT_REF" or pt2 == "GEO_REF":
			if pt2 == "OUTPUT_REF":
				geo = {"type": "OutputRef", "name": _advance().lexeme}
			elif pt2 == "GEO_REF":
				geo = {"type": "GeoRef", "name": _advance().lexeme}
			else:
				geo = {"type": "Ident", "name": _advance().lexeme}
		else:
			var t2 = _peek()
			var msg2 := "Expected geo reference in write3d() %s" % [_format_coords(t2)]
			_record_diagnostic("P005", msg2, t2)
			return {}
		var element_id = _parse_write_id()
		_expect("RPAREN", "Expect ')'")
		if _err:
			return {}
		var node := {"type": "Write3D", "tex3d": tex3d, "geo": geo, "loc": {"line": token_line, "col": token_col}}
		if element_id != null:
			node["_id"] = element_id
		return node
	var t_fallback = _peek()
	var fallback_msg := "Expected write or write3d %s" % [_format_coords(t_fallback)]
	_record_diagnostic("P005", fallback_msg, t_fallback)
	return {}

func _parse_write_id():
	if _peek().type != "COMMA" or _type_at(current + 1) != "IDENT" \
			or _tok(current + 1).lexeme != "_id" or _type_at(current + 2) != "COLON":
		return null
	_advance()
	var kwargs := {}
	_parse_kwarg(kwargs)
	return kwargs.get("_id")

const SUBCHAIN_KEYS := ["name", "id"]

# subchain(name?, id?) { .effect1() .effect2() } -> Subchain node.
func _parse_subchain_call() -> Dictionary:
	var name_token = _peek()
	var token_line = _get_token_prop(name_token, "line", null)
	var token_col = _get_token_prop(name_token, "col", null)
	_advance()  # consume 'subchain'
	_expect("LPAREN", "Expect '(' after subchain")
	if _err:
		return {}

	var arg_diagnostics: Array = []
	var report_arg_issue = func(code: String, message: String, tok) -> void:
		if strict_subchain_arguments:
			_record_diagnostic(code, message, tok, "error")
			return
		var pos = null
		if tok != null:
			if typeof(tok) == TYPE_DICTIONARY:
				pos = tok.get("position", null)
			elif "position" in tok:
				pos = tok.position
		var has_pos: bool = false
		if pos is Dictionary:
			var p_line = pos.get("line")
			var p_col = pos.get("column")
			var p_start = pos.get("start")
			var p_end = pos.get("end")
			var is_int_pline: bool = typeof(p_line) == TYPE_INT or (typeof(p_line) == TYPE_FLOAT and floor(p_line) == p_line and not is_nan(p_line) and not is_inf(p_line))
			var is_int_pcol: bool = typeof(p_col) == TYPE_INT or (typeof(p_col) == TYPE_FLOAT and floor(p_col) == p_col and not is_nan(p_col) and not is_inf(p_col))
			var is_int_pstart: bool = typeof(p_start) == TYPE_INT or (typeof(p_start) == TYPE_FLOAT and floor(p_start) == p_start and not is_nan(p_start) and not is_inf(p_start))
			var is_int_pend: bool = typeof(p_end) == TYPE_INT or (typeof(p_end) == TYPE_FLOAT and floor(p_end) == p_end and not is_nan(p_end) and not is_inf(p_end))
			if is_int_pline and p_line > 0 and is_int_pcol and p_col > 0 and is_int_pstart and p_start >= 0 and is_int_pend and p_end >= p_start:
				has_pos = true

		var t_line = _get_token_prop(tok, "line", null)
		var t_col = _get_token_prop(tok, "col", null)
		var is_int_tline: bool = typeof(t_line) == TYPE_INT or (typeof(t_line) == TYPE_FLOAT and floor(t_line) == t_line and not is_nan(t_line) and not is_inf(t_line))
		var is_int_tcol: bool = typeof(t_col) == TYPE_INT or (typeof(t_col) == TYPE_FLOAT and floor(t_col) == t_col and not is_nan(t_col) and not is_inf(t_col))
		var has_loc: bool = is_int_tline and t_line > 0 and is_int_tcol and t_col > 0

		var report := {
			"code": code,
			"message": message,
			"severity": Diagnostics.severity(code),
		}
		if has_pos:
			report["location"] = {"line": int(pos["line"]), "column": int(pos["column"])}
			report["span"] = {"start": int(pos["start"]), "end": int(pos["end"])}
		elif has_loc:
			report["location"] = {"line": int(t_line), "column": int(t_col)}
		arg_diagnostics.push_back(report)

	var kwargs := {}
	if _peek().type != "RPAREN":
		if _peek().type == "STRING":
			kwargs["name"] = {"type": "String", "value": _advance().lexeme}
		elif _peek().type == "IDENT" and _type_at(current + 1) == "COLON":
			while _peek().type == "IDENT" and _type_at(current + 1) == "COLON" and not _err:
				var key_token = _advance()
				var key: String = key_token.lexeme
				_advance()  # consume ':'
				if _peek().type != "STRING":
					var t = _peek()
					var msg := "Expected string value for subchain %s %s" % [key, _format_coords(t)]
					_record_diagnostic("P006", msg, t)
					return {}
				var val_token = _advance()
				var value: String = val_token.lexeme
				if not SUBCHAIN_KEYS.has(key):
					report_arg_issue.call("P008", "Unknown subchain argument '%s' %s. Valid keys: name, id. The value is discarded." % [key, _format_coords(key_token)], key_token)
					if _err:
						return {}
				elif kwargs.has(key):
					report_arg_issue.call("P009", "Duplicate subchain argument '%s' %s. The last value wins." % [key, _format_coords(key_token)], key_token)
					if _err:
						return {}
				kwargs[key] = {"type": "String", "value": value}
				if _peek().type == "COMMA":
					_advance()
				elif _peek().type == "IDENT" and _type_at(current + 1) == "COLON":
					var next_tok = _peek()
					report_arg_issue.call("P010", "Missing ',' between subchain arguments %s" % [_format_coords(next_tok)], next_tok)
					if _err:
						return {}
	_expect("RPAREN", "Expect ')' after subchain arguments")
	if _err:
		return {}
	_expect("LBRACE", "Expect '{' to start subchain body")
	if _err:
		return {}
	var body: Array = []
	while _peek().type != "RBRACE" and not _err:
		var leading_comments := _collect_comments()
		if _peek().type == "RBRACE":
			break
		if _peek().type != "DOT":
			var t = _peek()
			var msg := "Expected '.' before chain element in subchain body %s" % [_format_coords(t)]
			_record_diagnostic("P006", msg, t)
			return {}
		_advance()  # consume '.'
		var post_dot_comments := _collect_comments()
		var all_comments: Array = []
		all_comments.append_array(leading_comments)
		all_comments.append_array(post_dot_comments)
		var call = _parse_call()
		if _err:
			return {}
		if all_comments.size() > 0:
			call["leadingComments"] = all_comments
		body.push_back(call)
	_expect("RBRACE", "Expect '}' to end subchain body")
	if _err:
		return {}
	if body.size() == 0:
		var msg := "Subchain body cannot be empty %s" % [_format_coords(name_token)]
		_record_diagnostic("P006", msg, name_token)
		return {}
	var node := {
		"type": "Subchain",
		"name": (kwargs["name"]["value"] if kwargs.has("name") else null),
		"id": (kwargs["id"]["value"] if kwargs.has("id") else null),
		"body": body,
		"loc": {"line": token_line, "col": token_col},
	}
	if arg_diagnostics.size() > 0:
		node["subchainArgumentDiagnostics"] = arg_diagnostics
	return node

func _parse_from_namespace_keyword():
	var token = _peek()
	if token == null or token.type == "IDENT" or not NAMESPACE_TOKENS.has(String(token.type)):
		return null
	if not Tags.is_valid_namespace(token.lexeme):
		return null
	var next_index := current + 1
	while _type_at(next_index) == "COMMENT":
		next_index += 1
	var next_type = _type_at(next_index)
	if next_type != "COMMA" and next_type != "RPAREN":
		return null
	_advance()
	var ident := {"type": "Ident", "name": token.lexeme}
	var pos = _get_token_prop(token, "position", null)
	if pos != null:
		ident["position"] = pos.duplicate()
	return ident

func _skip_comments() -> void:
	while _peek().type == "COMMENT":
		_advance()

func _parse_call():
	var name_token = _expect("IDENT", "Expected identifier")
	# Inline namespace syntax (e.g., nd.noise()) is forbidden.
	if _peek().type == "DOT":
		var next = _tok(current + 1)
		if next != null and next.type == "IDENT":
			var after = _tok(current + 2)
			if after != null and after.type == "LPAREN":
				var msg := "Inline namespace syntax '%s.%s()' is not allowed. Use 'search %s' at the start of the program instead, %s" % [name_token.lexeme, next.lexeme, name_token.lexeme, _format_coords(name_token)]
				_record_diagnostic("P007", msg, name_token)
				return {}
	_expect("LPAREN", "Expect '('")
	if _err:
		return {}
	var args: Array = []
	var kwargs := {}
	var keyword := false
	var positional := false
	var allow_mixed: bool = name_token.lexeme == "midi" or name_token.lexeme == "audio"
	_skip_comments()
	if _peek().type != "RPAREN":
		while true:
			_skip_comments()
			if _peek().type == "IDENT" and _type_at(current + 1) == "COLON":
				if positional and not allow_mixed:
					var t = _peek()
					var msg := "Cannot mix positional and keyword arguments %s" % [_format_coords(t)]
					_record_diagnostic("P007", msg, t)
					return {}
				keyword = true
				_parse_kwarg(kwargs)
				if _err:
					return {}
			else:
				if keyword and not allow_mixed:
					var t = _peek()
					var msg := "Cannot mix positional and keyword arguments %s" % [_format_coords(t)]
					_record_diagnostic("P007", msg, t)
					return {}
				positional = true
				var from_namespace = null
				if name_token.lexeme == "from" and args.is_empty() and not keyword:
					from_namespace = _parse_from_namespace_keyword()
				args.push_back(from_namespace if from_namespace != null else _parse_arg())
				if _err:
					return {}
			_skip_comments()
			if _peek().type != "COMMA":
				break
			_advance()
			_skip_comments()
			if _peek().type == "RPAREN":
				break
	_expect("RPAREN", "Expect ')'")
	if _err:
		return {}
	var call := {
		"type": "Call",
		"name": name_token.lexeme,
		"args": args,
		"loc": _node_loc(name_token),
	}
	if keyword:
		call["kwargs"] = kwargs

	var lexeme: String = name_token.lexeme
	if lexeme == "from":
		return _transform_from(call, name_token)
	if lexeme == "osc":
		var osc_kwargs := ["type", "min", "max", "speed", "offset", "seed"]
		var has_type_kwarg := kwargs.has("type")
		var first_arg_is_osckind = args.size() > 0 and args[0] != null and args[0].get("type") == "Member" and args[0].get("path") is Array and args[0].get("path").size() > 0 and args[0].get("path")[0] == "oscKind"
		var is_bare_osc := args.size() == 0 and kwargs.is_empty()
		var has_only_osc_kwargs := not kwargs.is_empty() and _all_keys_in(kwargs, osc_kwargs)
		if has_type_kwarg or first_arg_is_osckind or is_bare_osc or has_only_osc_kwargs:
			return _transform_osc(call, name_token)
		# else fall through: synth.osc generator effect
	if lexeme == "midi":
		return _transform_midi(call, name_token)
	if lexeme == "audio":
		return _transform_audio(call, name_token)
	if lexeme == "read":
		var surface = _arg(args, 0)
		if surface == null:
			surface = kwargs.get("tex")
		if surface == null:
			surface = kwargs.get("surface")
		var node := {"type": "Read", "surface": surface, "loc": {"line": name_token.line, "col": name_token.col}}
		var sk = kwargs.get("_skip")
		if sk is Dictionary and sk.get("type") == "Boolean" and sk.get("value") == true:
			node["_skip"] = true
		if kwargs.has("_id"):
			node["_id"] = kwargs["_id"]
		return node
	if lexeme == "read3d":
		var tex3d = _arg(args, 0)
		if tex3d == null:
			tex3d = kwargs.get("tex3d")
		var geo = _arg(args, 1)
		if geo == null:
			geo = kwargs.get("geo")
		var node := {"type": "Read3D", "tex3d": tex3d, "geo": (geo if geo != null else null), "loc": {"line": name_token.line, "col": name_token.col}}
		var sk = kwargs.get("_skip")
		if sk is Dictionary and sk.get("type") == "Boolean" and sk.get("value") == true:
			node["_skip"] = true
		if kwargs.has("_id"):
			node["_id"] = kwargs["_id"]
		return node
	return call

func _all_keys_in(d: Dictionary, allowed: Array) -> bool:
	for k in d.keys():
		if not allowed.has(k):
			return false
	return true

func _arg(args: Array, i: int):
	return args[i] if i < args.size() else null

func _parse_arg():
	return _parse_additive()

func _parse_additive():
	var node = _parse_multiplicative()
	while _peek().type == "PLUS" or _peek().type == "MINUS":
		var op: String = _advance().type
		var right = _parse_multiplicative()
		var l := _to_number(node)
		var r := _to_number(right)
		node = {"type": "Number", "value": (l + r if op == "PLUS" else l - r), "loc": _loc_of(node)}
	return node

func _parse_multiplicative():
	var node = _parse_unary()
	while _peek().type == "STAR" or _peek().type == "SLASH":
		var op: String = _advance().type
		var right = _parse_unary()
		var l := _to_number(node)
		var r := _to_number(right)
		node = {"type": "Number", "value": (l * r if op == "STAR" else l / r), "loc": _loc_of(node)}
	return node

func _parse_unary():
	if _peek().type == "PLUS":
		_advance()
		return _parse_unary()
	if _peek().type == "MINUS":
		_advance()
		var val = _parse_unary()
		return {"type": "Number", "value": -_to_number(val), "loc": _loc_of(val)}
	return _parse_primary()

func _parse_primary():
	var token = _peek()
	match token.type:
		"NUMBER":
			_advance()
			return {"type": "Number", "value": token.lexeme.to_float(), "loc": _node_loc(token)}
		"STRING":
			_advance()
			return {"type": "String", "value": token.lexeme, "loc": _node_loc(token)}
		"HEX":
			_advance()
			var hex: String = token.lexeme.substr(1)
			var r := 0.0
			var g := 0.0
			var b := 0.0
			var a := 1.0
			if hex.length() == 3:
				r = float((hex[0] + hex[0]).hex_to_int())
				g = float((hex[1] + hex[1]).hex_to_int())
				b = float((hex[2] + hex[2]).hex_to_int())
			elif hex.length() == 6:
				r = float(hex.substr(0, 2).hex_to_int())
				g = float(hex.substr(2, 2).hex_to_int())
				b = float(hex.substr(4, 2).hex_to_int())
			elif hex.length() == 8:
				r = float(hex.substr(0, 2).hex_to_int())
				g = float(hex.substr(2, 2).hex_to_int())
				b = float(hex.substr(4, 2).hex_to_int())
				a = float(hex.substr(6, 2).hex_to_int()) / 255.0
			return {"type": "Color", "value": [r / 255.0, g / 255.0, b / 255.0, a], "loc": _node_loc(token)}
		"LBRACKET":
			var start_token = token
			_advance()
			var elements: Array = []
			_skip_comments()
			if _peek().type != "RBRACKET":
				elements.push_back(_parse_arg())
				_skip_comments()
				while _peek().type == "COMMA":
					_advance()
					_skip_comments()
					if _peek().type == "RBRACKET":
						break
					elements.push_back(_parse_arg())
					_skip_comments()
			if _peek().type != "RBRACKET":
				var t = _peek()
				var msg := "Expected ']' %s" % [_format_coords(t)]
				_record_diagnostic("P001", msg, t)
				return {}
			else:
				_advance()
			var start_line = _get_token_prop(start_token, "line", null)
			var start_col = _get_token_prop(start_token, "col", null)
			var bracket_pos = _get_token_prop(start_token, "position", null)
			var arr_node := {
				"type": "ArrayLiteral",
				"elements": elements,
				"loc": {"line": start_line, "col": start_col} if (start_line != null and start_col != null) else null
			}
			if bracket_pos is Dictionary:
				arr_node["position"] = {
					"line": bracket_pos.get("line"),
					"column": bracket_pos.get("column"),
					"start": bracket_pos.get("start"),
					"end": bracket_pos.get("end"),
				}
			return arr_node
		"FUNC":
			_advance()
			return {"type": "Func", "src": token.lexeme}
		"TRUE":
			_advance()
			return {"type": "Boolean", "value": true, "loc": _node_loc(token)}
		"FALSE":
			_advance()
			return {"type": "Boolean", "value": false, "loc": _node_loc(token)}
		"IDENT":
			if token.lexeme == "Math" and _type_at(current + 1) == "DOT" and _type_at(current + 2) == "IDENT" and _tok(current + 2) != null and _tok(current + 2).lexeme == "PI":
				_advance(); _advance(); _advance()
				return {"type": "Number", "value": PI, "loc": _node_loc(token)}
			if _type_at(current + 1) == "LPAREN" or _has_call_after_dot(current):
				var chain = _parse_chain("expression")
				return chain[0] if chain.size() == 1 else {"type": "Chain", "chain": chain}
			_advance()
			var path: Array = [token.lexeme]
			while _peek().type == "DOT":
				var next = _tok(current + 1)
				if next == null:
					break
				if _type_at(current + 2) == "LPAREN":
					break
				if not MEMBER_TOKENS.has(next.type):
					var msg := "Expected identifier after '.' %s" % [_format_coords(next)]
					_record_diagnostic("P001", msg, next)
					return {}
				_advance()  # consume '.'
				_advance()  # consume segment token
				path.push_back(next.lexeme)
			if path.size() > 1:
				return {"type": "Member", "path": path}
			var ident := {"type": "Ident", "name": path[0]}
			# Private source position for structured diagnostics; the parity
			# dumps strip it (the reference stores it non-enumerable).
			if token.position != null:
				ident["position"] = token.position.duplicate()
			return ident
		"OUTPUT_REF":
			_advance()
			return {"type": "OutputRef", "name": token.lexeme}
		"SOURCE_REF":
			_advance()
			return {"type": "SourceRef", "name": token.lexeme}
		"VOL_REF":
			_advance()
			return {"type": "VolRef", "name": token.lexeme}
		"GEO_REF":
			_advance()
			return {"type": "GeoRef", "name": token.lexeme}
		"XYZ_REF":
			_advance()
			return {"type": "XyzRef", "name": token.lexeme}
		"VEL_REF":
			_advance()
			return {"type": "VelRef", "name": token.lexeme}
		"RGBA_REF":
			_advance()
			return {"type": "RgbaRef", "name": token.lexeme}
		"MESH_REF":
			_advance()
			return {"type": "MeshRef", "name": token.lexeme}
		"LPAREN":
			_advance()
			var expr = _parse_additive()
			_expect("RPAREN", "Expect ')'")
			return expr
	var msg := "Unexpected token %s %s" % [token.type, _format_coords(token)]
	_record_diagnostic("P001", msg, token)
	_advance()
	return {"type": "Ident", "name": ""}

func _to_number(node) -> float:
	if not (node is Dictionary) or node.get("type") != "Number":
		var loc = node.get("loc") if (node is Dictionary and node.has("loc") and node.get("loc") is Dictionary) else null
		var pos = node.get("position") if (node is Dictionary and node.has("position") and node.get("position") is Dictionary) else null
		var token = {
			"line": loc.get("line") if loc != null else null,
			"col": loc.get("col") if loc != null else null,
			"position": pos,
		}
		_record_diagnostic("P001", "Expected number", token)
		return 0.0
	return float(node.get("value"))

func _parse_kwarg(obj: Dictionary) -> void:
	var key = _expect("IDENT", "Expected identifier").lexeme
	_expect("COLON", "Expect ':'")
	_skip_comments()
	if not EXPR_START.has(_peek().type):
		var t = _peek()
		var msg := "Expected expression after '=' %s" % [_format_coords(t)]
		_record_diagnostic("P001", msg, t)
		return
	obj[key] = _parse_arg()
