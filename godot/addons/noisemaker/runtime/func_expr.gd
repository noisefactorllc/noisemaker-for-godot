# func_expr.gd — evaluate stored DSL function expressions against frame state.
#
# The reference validator compiles a Func argument with
# `new Function('state', 'seed', 'with(state){ return <src>; }')` and the
# reference pipeline evaluates it each frame for `type: "int"` parameters
# (`isRuntimeIntegerFunction`). GDScript has no JS eval, so stored Func source
# text is parsed and evaluated here with JavaScript binary64 number semantics,
# short-circuiting logical/ternary operators, Math.* helpers, and strict
# non-numeric operand rejection.
extends RefCounted

const _MATH_CONSTANTS := {
	"PI": PI,
	"E": 2.718281828459045,
	"LN2": 0.6931471805599453,
	"LN10": 2.302585092994046,
	"LOG2E": 1.4426950408889634,
	"LOG10E": 0.4342944819032518,
	"SQRT2": 1.4142135623730951,
	"SQRT1_2": 0.7071067811865476,
}

const _MULTI_OPS := [
	"===", "!==", "==", "!=", "<=", ">=", "&&", "||", "**",
]

const _SINGLE_OPS := "+-*/%<>!?:().,"

static func evaluate(source: String, state: Dictionary) -> Dictionary:
	var text := source.strip_edges()
	if text.is_empty():
		return {"ok": false, "value": null, "error": "empty function source"}
	if text.begins_with("()"):
		var after_parens := text.substr(2).strip_edges()
		if after_parens.begins_with("=>"):
			text = after_parens.substr(2).strip_edges()
	if text.find("=>") >= 0:
		return {"ok": false, "value": null, "error": "function parameters are not supported: %s" % source}
	var lexed := _tokenize(text)
	if not lexed["ok"]:
		return {"ok": false, "value": null, "error": lexed["error"]}
	var parser := _ExprParser.new(lexed["tokens"], state)
	var result = parser.parse()
	if not parser.error.is_empty():
		return {"ok": false, "value": null, "error": parser.error}
	return {"ok": true, "value": result, "error": ""}

static func _is_digit(ch: String) -> bool:
	return ch >= "0" and ch <= "9"

static func _is_ident_start(ch: String) -> bool:
	return (ch >= "a" and ch <= "z") or (ch >= "A" and ch <= "Z") or ch == "_" or ch == "$"

static func _is_ident_part(ch: String) -> bool:
	return _is_ident_start(ch) or _is_digit(ch)

static func _is_space(ch: String) -> bool:
	return ch == " " or ch == "\t" or ch == "\n" or ch == "\r"

static func _tokenize(src: String) -> Dictionary:
	var tokens: Array = []
	var n := src.length()
	var i := 0
	while i < n:
		var ch := src[i]
		if _is_space(ch):
			i += 1
			continue
		if _is_digit(ch) or (ch == "." and i + 1 < n and _is_digit(src[i + 1])):
			var start := i
			var has_dot := false
			while i < n and _is_digit(src[i]):
				i += 1
			if i < n and src[i] == ".":
				has_dot = true
				i += 1
				while i < n and _is_digit(src[i]):
					i += 1
			if i < n and (src[i] == "e" or src[i] == "E"):
				var exp_pos := i
				i += 1
				if i < n and (src[i] == "+" or src[i] == "-"):
					i += 1
				var exp_digits := i
				while i < n and _is_digit(src[i]):
					i += 1
				if i == exp_digits:
					return {"ok": false, "tokens": [], "error": "malformed exponent at %d in %s" % [exp_pos, src]}
			var raw := src.substr(start, i - start)
			if not raw.is_valid_float() and not raw.is_valid_int():
				return {"ok": false, "tokens": [], "error": "invalid number '%s'" % raw}
			var val := float(raw)
			if not has_dot and raw.find("e") < 0 and raw.find("E") < 0 and raw.is_valid_int():
				# Preserve exact value in float64 (matching JS binary64 numbers).
				val = float(raw)
			tokens.append(["num", val])
			continue
		if _is_ident_start(ch):
			var start := i
			i += 1
			while i < n and _is_ident_part(src[i]):
				i += 1
			tokens.append(["id", src.substr(start, i - start)])
			continue
		var matched_op := ""
		for op in _MULTI_OPS:
			if src.substr(i, op.length()) == op:
				matched_op = op
				break
		if not matched_op.is_empty():
			tokens.append(["op", matched_op])
			i += matched_op.length()
			continue
		if _SINGLE_OPS.find(ch) >= 0:
			tokens.append(["op", ch])
			i += 1
			continue
		return {"ok": false, "tokens": [], "error": "unsupported character '%s' at %d in %s" % [ch, i, src]}
	return {"ok": true, "tokens": tokens, "error": ""}


class _ExprParser extends RefCounted:
	var _tokens: Array
	var _state: Dictionary
	var _index: int = 0
	var _suppress: int = 0
	var error: String = ""

	func _init(tokens: Array, state: Dictionary) -> void:
		_tokens = tokens
		_state = state

	func _fail(msg: String) -> float:
		if error.is_empty():
			error = msg
		return 0.0

	func _peek() -> Array:
		if _index < _tokens.size():
			return _tokens[_index]
		return ["eof", ""]

	func _take() -> Array:
		var tok := _peek()
		_index += 1
		return tok

	func _accept(op: String) -> bool:
		var tok := _peek()
		if tok[0] == "op" and tok[1] == op:
			_index += 1
			return true
		return false

	func _expect(op: String) -> bool:
		if _accept(op):
			return true
		_fail("expected '%s' near token %d" % [op, _index])
		return false

	static func _signbit(x: float) -> bool:
		return (x < 0.0) or (x == 0.0 and (1.0 / x) == -INF)

	static func _js_truthy(v) -> bool:
		var t := typeof(v)
		if t == TYPE_BOOL:
			return v
		if t == TYPE_INT:
			return v != 0
		if t == TYPE_FLOAT:
			return not is_nan(v) and v != 0.0
		if t == TYPE_STRING:
			return not str(v).is_empty()
		if t == TYPE_NIL:
			return false
		return true

	func _num(v, op: String) -> float:
		if _suppress > 0 or not error.is_empty():
			return 0.0
		var t := typeof(v)
		if t == TYPE_INT or t == TYPE_FLOAT:
			return float(v)
		return _fail("operator '%s' needs numeric operands, got %s" % [op, str(v)])

	func _bool_not(v) -> bool:
		if _suppress > 0 or not error.is_empty():
			return false
		var t := typeof(v)
		if t == TYPE_BOOL:
			return not v
		if t == TYPE_INT:
			return v == 0
		if t == TYPE_FLOAT:
			return is_nan(v) or v == 0.0
		_fail("operator '!' needs boolean or numeric operand, got %s" % str(v))
		return false

	func _divide(left_raw, right_raw) -> float:
		var left := _num(left_raw, "/")
		var right := _num(right_raw, "/")
		if _suppress > 0 or not error.is_empty():
			return 0.0
		if is_nan(left) or is_nan(right):
			return NAN
		if right == 0.0:
			if left == 0.0:
				return NAN
			var neg := _signbit(left) != _signbit(right)
			return -INF if neg else INF
		return left / right

	func _remainder(left_raw, right_raw) -> float:
		var left := _num(left_raw, "%")
		var right := _num(right_raw, "%")
		if _suppress > 0 or not error.is_empty():
			return 0.0
		if is_nan(left) or is_nan(right) or right == 0.0 or is_inf(left):
			return NAN
		if is_inf(right):
			return left
		return fmod(left, right)

	func _power(left_raw, right_raw) -> float:
		var left := _num(left_raw, "**")
		var right := _num(right_raw, "**")
		if _suppress > 0 or not error.is_empty():
			return 0.0
		if is_nan(right):
			return NAN
		if right == 0.0:
			return 1.0
		if is_nan(left):
			return NAN
		if abs(left) == 1.0 and is_inf(right):
			return NAN
		return pow(left, right)

	static func _js_round(x: float) -> float:
		if is_nan(x) or is_inf(x) or x == 0.0:
			return x
		var f: float = floor(x)
		var r: float = (f + 1.0) if (x - f) >= 0.5 else f
		if r == 0.0 and x < 0.0:
			return -0.0
		return r

	func _eval_math_call(method: String, args: Array) -> float:
		if _suppress > 0 or not error.is_empty():
			return 0.0
		var nums: Array = []
		for a in args:
			nums.append(_num(a, "Math." + method))
			if not error.is_empty():
				return 0.0
		match method:
			"abs":
				if nums.size() < 1:
					return NAN
				return abs(nums[0])
			"floor":
				if nums.size() < 1:
					return NAN
				return floor(nums[0])
			"ceil":
				if nums.size() < 1:
					return NAN
				return ceil(nums[0])
			"round":
				if nums.size() < 1:
					return NAN
				return _js_round(nums[0])
			"trunc":
				if nums.size() < 1:
					return NAN
				if is_nan(nums[0]) or is_inf(nums[0]) or nums[0] == 0.0:
					return nums[0]
				return ceil(nums[0]) if nums[0] < 0.0 else floor(nums[0])
			"min":
				if nums.is_empty():
					return INF
				var best: float = nums[0]
				for v in nums:
					if is_nan(v):
						return NAN
					if v < best:
						best = v
				return best
			"max":
				if nums.is_empty():
					return -INF
				var best: float = nums[0]
				for v in nums:
					if is_nan(v):
						return NAN
					if v > best:
						best = v
				return best
			"sin":
				return NAN if nums.is_empty() else sin(nums[0])
			"cos":
				return NAN if nums.is_empty() else cos(nums[0])
			"tan":
				return NAN if nums.is_empty() else tan(nums[0])
			"asin":
				return NAN if nums.is_empty() else asin(nums[0])
			"acos":
				return NAN if nums.is_empty() else acos(nums[0])
			"atan":
				return NAN if nums.is_empty() else atan(nums[0])
			"atan2":
				return NAN if nums.size() < 2 else atan2(nums[0], nums[1])
			"sqrt":
				if nums.is_empty() or is_nan(nums[0]) or nums[0] < 0.0:
					return NAN
				return sqrt(nums[0])
			"pow":
				return NAN if nums.size() < 2 else _power(nums[0], nums[1])
			"exp":
				return NAN if nums.is_empty() else exp(nums[0])
			"log":
				if nums.is_empty() or is_nan(nums[0]) or nums[0] < 0.0:
					return NAN
				if nums[0] == 0.0:
					return -INF
				return log(nums[0])
			"sign":
				if nums.is_empty() or is_nan(nums[0]) or nums[0] == 0.0:
					return NAN if nums.is_empty() else nums[0]
				return 1.0 if nums[0] > 0.0 else -1.0
		return _fail("unsupported Math.%s()" % method)

	func _skip_ternary() -> void:
		_suppress += 1
		_ternary()
		_suppress -= 1

	func _skip_logical_and() -> void:
		_suppress += 1
		_logical_and()
		_suppress -= 1

	func _skip_equality() -> void:
		_suppress += 1
		_equality()
		_suppress -= 1

	func parse():
		var val = _ternary()
		if error.is_empty() and _index != _tokens.size():
			_fail("unexpected token '%s'" % str(_peek()[1]))
		return val

	func _ternary():
		var test = _logical_or()
		if not error.is_empty():
			return 0.0
		if _accept("?"):
			if _suppress == 0 and _js_truthy(test):
				var yes = _ternary()
				if not _expect(":"):
					return 0.0
				_skip_ternary()
				return yes
			_skip_ternary()
			if not _expect(":"):
				return 0.0
			var no = _ternary()
			return no if _suppress == 0 else 0.0
		return test

	func _logical_or():
		var val = _logical_and()
		while error.is_empty() and _accept("||"):
			if _suppress > 0 or _js_truthy(val):
				_skip_logical_and()
			else:
				val = _logical_and()
		return val

	func _logical_and():
		var val = _equality()
		while error.is_empty() and _accept("&&"):
			if _suppress > 0 or not _js_truthy(val):
				_skip_equality()
			else:
				val = _equality()
		return val

	func _equality():
		var val = _relational()
		while error.is_empty():
			var tok := _peek()
			if tok[0] == "op" and tok[1] in ["==", "===", "!=", "!=="]:
				var op: String = tok[1]
				_index += 1
				var right = _relational()
				if _suppress > 0 or not error.is_empty():
					val = false
				else:
					var eq := _num(val, op) == _num(right, op)
					val = (not eq) if op.begins_with("!") else eq
			else:
				return val
		return val

	func _relational():
		var val = _additive()
		while error.is_empty():
			var tok := _peek()
			if tok[0] == "op" and tok[1] in ["<", "<=", ">", ">="]:
				var op: String = tok[1]
				_index += 1
				var right = _additive()
				if _suppress > 0 or not error.is_empty():
					val = false
				else:
					var left := _num(val, op)
					var other := _num(right, op)
					match op:
						"<": val = left < other
						"<=": val = left <= other
						">": val = left > other
						">=": val = left >= other
			else:
				return val
		return val

	func _additive():
		var val = _multiplicative()
		while error.is_empty():
			var tok := _peek()
			if tok[0] == "op" and tok[1] in ["+", "-"]:
				var op: String = tok[1]
				_index += 1
				var right = _multiplicative()
				if _suppress > 0 or not error.is_empty():
					val = 0.0
				else:
					var left := _num(val, op)
					var other := _num(right, op)
					val = (left + other) if op == "+" else (left - other)
			else:
				return val
		return val

	func _multiplicative():
		var val = _unary()
		while error.is_empty():
			var tok := _peek()
			if tok[0] == "op" and tok[1] in ["*", "/", "%"]:
				var op: String = tok[1]
				_index += 1
				var right = _unary()
				if _suppress > 0 or not error.is_empty():
					val = 0.0
				elif op == "*":
					val = _num(val, "*") * _num(right, "*")
				elif op == "/":
					val = _divide(val, right)
				else:
					val = _remainder(val, right)
			else:
				return val
		return val

	func _unary():
		if _accept("-"):
			var inner = _unary()
			return 0.0 if (_suppress > 0 or not error.is_empty()) else -_num(inner, "-")
		if _accept("+"):
			var inner = _unary()
			return 0.0 if (_suppress > 0 or not error.is_empty()) else _num(inner, "+")
		if _accept("!"):
			var inner = _unary()
			return false if (_suppress > 0 or not error.is_empty()) else _bool_not(inner)
		return _power_expr()

	func _power_expr():
		var val = _primary()
		if error.is_empty() and _accept("**"):
			var exp_val = _unary()
			return 0.0 if (_suppress > 0 or not error.is_empty()) else _power(val, exp_val)
		return val

	func _lookup_state(parts: Array) -> Dictionary:
		var full := ".".join(parts)
		if _state.has(full):
			return {"found": true, "value": _state[full]}
		if not _state.has(parts[0]):
			return {"found": false, "value": null}
		var cur = _state[parts[0]]
		for idx in range(1, parts.size()):
			var member: String = parts[idx]
			if cur is Dictionary and cur.has(member):
				cur = cur[member]
			elif cur is Array:
				if member == "x" and cur.size() > 0:
					cur = cur[0]
				elif member == "y" and cur.size() > 1:
					cur = cur[1]
				elif member == "z" and cur.size() > 2:
					cur = cur[2]
				elif member == "w" and cur.size() > 3:
					cur = cur[3]
				else:
					return {"found": false, "value": null}
			else:
				return {"found": false, "value": null}
		return {"found": true, "value": cur}

	func _primary():
		var tok := _take()
		var kind: String = tok[0]
		if kind == "num":
			return tok[1]
		if kind == "id":
			var ident: String = tok[1]
			if ident == "true":
				return true
			if ident == "false":
				return false
			if ident == "Infinity":
				return INF
			if ident == "NaN":
				return NAN
			if ident == "Math" and _accept("."):
				var mem := _take()
				if mem[0] != "id":
					return _fail("expected a member name after 'Math.'")
				var mname: String = mem[1]
				if _accept("("):
					var call_args: Array = []
					if not _accept(")"):
						while error.is_empty():
							call_args.append(_ternary())
							if _accept(")"):
								break
							if not _expect(","):
								return 0.0
					return _eval_math_call(mname, call_args)
				if _MATH_CONSTANTS.has(mname):
					return _MATH_CONSTANTS[mname]
				return _fail("unsupported Math.%s" % mname)
			if _accept("("):
				return _fail("function call '%s' is not supported" % ident)
			var parts: Array = [ident]
			while _accept("."):
				var mem := _take()
				if mem[0] != "id":
					return _fail("expected a member name after '.'")
				parts.append(mem[1])
			if _accept("("):
				return _fail("method call '%s' is not supported" % ".".join(parts))
			if _suppress > 0:
				return 0.0
			var found := _lookup_state(parts)
			if not found["found"]:
				return _fail("expression reads '%s', which the frame state does not hold" % ".".join(parts))
			return found["value"]
		if kind == "op" and tok[1] == "(":
			var val = _ternary()
			_expect(")")
			return val
		return _fail("unexpected token '%s'" % str(tok[1]))
