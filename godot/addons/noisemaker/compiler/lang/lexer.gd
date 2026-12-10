# lexer.gd — DSL tokenizer. Port of the REFERENCE shaders/src/lang/lexer.js (reference/01 §1),
# cross-checked against noisemaker-for-unity Compiler/Lang/Lexer.cs. Sources: upstream noisemaker +
# noisemaker-for-unity ONLY.
#
# PARITY-CRITICAL (reference/01 §1.4): 1-based line/col; col counts code units; tabs=1; '\n'
# resets col=1/line++. Rule order is load-bearing: comments, o/s refs, vol BEFORE vel (3rd char
# disambiguates), geo, xyz, rgba/mesh (4 prefix chars + digit), hex {3,6,8 digits} only, arrow
# FUNC, leading-dot number, single-char punctuation, triple-quote string, single/double string
# (escapes NOT decoded — raw inter-delimiter text), number, identifier/keyword, else error.
#
# GDScript adaptations: `j` is hoisted (GDScript may not block-scope a re-`var`'d name); lookahead
# goes through _at() (out-of-range String indexing ERRORS in GDScript, unlike JS `undefined`);
# errors push_error + return partials (no exceptions — the valid corpus never hits these paths,
# so full diagnostic-text parity is out of scope for graph-parity).
extends RefCounted

const Token = preload("res://addons/noisemaker/compiler/lang/token.gd")
const Diagnostics := preload("res://addons/noisemaker/compiler/lang/diagnostics.gd")

static var last_diagnostic = null
static var last_error: String = ""

static func get_last_diagnostic():
	return last_diagnostic

static func get_last_error() -> String:
	return last_error

static func _fail(code: String, message: String, start: int, end: int, s: String, tokens: Array) -> Array:
	var error_line := 1
	var column := 1
	for k in range(start):
		var code_pt := s.unicode_at(k)
		if code_pt == 10:
			error_line += 1
			column = 1
		else:
			column += 2 if code_pt > 0xFFFF else 1
	var start_u16 := s.substr(0, start).to_utf16_buffer().size() / 2
	var end_u16 := s.substr(0, end).to_utf16_buffer().size() / 2
	var diag := {
		"code": code,
		"stage": Diagnostics.stage(code),
		"severity": Diagnostics.severity(code),
		"message": message,
		"location": {"line": error_line, "column": column},
		"span": {"start": start_u16, "end": end_u16},
	}
	last_diagnostic = diag
	last_error = message
	push_error(message)
	return tokens

# RESERVED_KEYWORDS (reference/01 §1.3 — lexer.js, frozen). keyword text -> token-type string.
const KEYWORDS := {
	"let": "LET", "render": "RENDER", "write": "WRITE", "write3d": "WRITE3D",
	"true": "TRUE", "false": "FALSE", "if": "IF", "elif": "ELIF", "else": "ELSE",
	"break": "BREAK", "continue": "CONTINUE", "return": "RETURN",
	"search": "SEARCH", "subchain": "SUBCHAIN",
}

# single-char punctuation char -> token-type string (reference lexer's punctuation if-chain).
const _SINGLE := {
	".": "DOT", "(": "LPAREN", ")": "RPAREN", "{": "LBRACE", "}": "RBRACE",
	"[": "LBRACKET", "]": "RBRACKET", ",": "COMMA", ":": "COLON", "=": "EQUAL",
	";": "SEMICOLON", "+": "PLUS", "-": "MINUS", "*": "STAR", "/": "SLASH",
}

const _NUL := ""  # out-of-range sentinel (JS reads undefined; "" never matches a real char test)

static func _is_digit(c: String) -> bool:
	return c >= "0" and c <= "9"

static func _is_ident_part(c: String) -> bool:
	return _is_letter(c) or _is_digit(c) or c == "_"

static func _is_letter(c: String) -> bool:
	return (c >= "a" and c <= "z") or (c >= "A" and c <= "Z")

static func _is_hex(c: String) -> bool:
	return (c >= "0" and c <= "9") or (c >= "a" and c <= "f") or (c >= "A" and c <= "F")

static func _at(s: String, k: int, n: int) -> String:
	return s[k] if (k >= 0 and k < n) else _NUL

static func _add(tokens: Array, s: String, anchor_state: Array, type: String, lexeme: String, line: int, col: int, tok_start: int, tok_end: int) -> void:
	var anchor: int = anchor_state[2]
	var src_line: int = anchor_state[0]
	var src_col: int = anchor_state[1]
	var u16_offset: int = anchor_state[3]
	for offset in range(anchor, tok_start):
		var code_pt := s.unicode_at(offset)
		if code_pt == 10:
			src_line += 1
			src_col = 1
		else:
			src_col += 2 if code_pt > 0xFFFF else 1
		u16_offset += 2 if code_pt > 0xFFFF else 1
	var start_l := src_line
	var start_c := src_col
	var u16_start := u16_offset
	for offset in range(tok_start, tok_end):
		var code_pt := s.unicode_at(offset)
		if code_pt == 10:
			src_line += 1
			src_col = 1
		else:
			src_col += 2 if code_pt > 0xFFFF else 1
		u16_offset += 2 if code_pt > 0xFFFF else 1
	var u16_end := u16_offset
	anchor_state[0] = src_line
	anchor_state[1] = src_col
	anchor_state[2] = tok_end
	anchor_state[3] = u16_offset
	var pos := {
		"line": start_l,
		"column": start_c,
		"start": u16_start,
		"end": u16_end,
	}
	tokens.append(Token.new(type, lexeme, line, col, pos))

# Tokenize `src` into an Array of Token, ending in one EOF token (reference/01 §1).
static func lex(src) -> Array:
	last_diagnostic = null
	last_error = ""
	var tokens: Array = []
	if src == null:
		src = ""
	var s: String = src
	var n := s.length()
	var i := 0
	var line := 1
	var col := 1
	var anchor_state: Array = [1, 1, 0, 0]

	while i < n:
		var ch := s[i]

		if ch == " " or ch == "\t" or ch == "\r":
			i += 1; col += 1; continue
		if ch == "\n":
			i += 1; line += 1; col = 1; continue

		var start_line := line
		var start_col := col
		var j := 0

		# line comment //...
		if ch == "/" and _at(s, i + 1, n) == "/":
			j = i + 2
			while j < n and s[j] != "\n":
				j += 1
			_add(tokens, s, anchor_state, "COMMENT", s.substr(i, j - i), start_line, start_col, i, j)
			col += s.substr(i, j - i).to_utf16_buffer().size() / 2; i = j; continue

		# block comment /* ... */
		if ch == "/" and _at(s, i + 1, n) == "*":
			j = i + 2
			var end_line := line
			var end_col := col + 2
			while j < n and not (s[j] == "*" and _at(s, j + 1, n) == "/"):
				if s[j] == "\n":
					end_line += 1; end_col = 1
				else:
					end_col += 2 if s.unicode_at(j) > 0xFFFF else 1
				j += 1
			if j >= n:
				return _fail("L003", "Unterminated comment at line %d col %d" % [start_line, start_col], i, n, s, tokens)
			j += 2
			_add(tokens, s, anchor_state, "COMMENT", s.substr(i, j - i), start_line, start_col, i, j)
			line = end_line; col = end_col + 2; i = j; continue

		# output or source reference (o/s + digit)
		if (ch == "o" or ch == "s") and _is_digit(_at(s, i + 1, n)):
			j = i + 1
			while j < n and _is_digit(s[j]):
				j += 1
			if not _is_ident_part(_at(s, j, n)):
				var lexeme := s.substr(i, j - i)
				var tt := "OUTPUT_REF" if ch == "o" else "SOURCE_REF"
				var is_member_segment := tokens.size() > 0 and (tokens[tokens.size() - 1] as Token).type == "DOT"
				if tt == "OUTPUT_REF" and not is_member_segment and not (lexeme.length() == 2 and lexeme[1] >= "0" and lexeme[1] <= "7"):
					return _fail("L004", "Output surface reference '%s' is out of range; expected o0-o7 at line %d col %d" % [lexeme, start_line, start_col], i, j, s, tokens)
				_add(tokens, s, anchor_state, tt, lexeme, start_line, start_col, i, j)
				col += j - i; i = j; continue

		# vol reference (vol + digit) — tested BEFORE vel
		if ch == "v" and _at(s, i + 1, n) == "o" and _at(s, i + 2, n) == "l" and _is_digit(_at(s, i + 3, n)):
			j = i + 3
			while j < n and _is_digit(s[j]):
				j += 1
			if not _is_ident_part(_at(s, j, n)):
				_add(tokens, s, anchor_state, "VOL_REF", s.substr(i, j - i), start_line, start_col, i, j)
				col += j - i; i = j; continue

		# geo reference (geo + digit)
		if ch == "g" and _at(s, i + 1, n) == "e" and _at(s, i + 2, n) == "o" and _is_digit(_at(s, i + 3, n)):
			j = i + 3
			while j < n and _is_digit(s[j]):
				j += 1
			if not _is_ident_part(_at(s, j, n)):
				_add(tokens, s, anchor_state, "GEO_REF", s.substr(i, j - i), start_line, start_col, i, j)
				col += j - i; i = j; continue

		# xyz reference (xyz + digit)
		if ch == "x" and _at(s, i + 1, n) == "y" and _at(s, i + 2, n) == "z" and _is_digit(_at(s, i + 3, n)):
			j = i + 3
			while j < n and _is_digit(s[j]):
				j += 1
			if not _is_ident_part(_at(s, j, n)):
				_add(tokens, s, anchor_state, "XYZ_REF", s.substr(i, j - i), start_line, start_col, i, j)
				col += j - i; i = j; continue

		# vel reference (vel + digit) — v disambiguated from vol by 3rd char
		if ch == "v" and _at(s, i + 1, n) == "e" and _at(s, i + 2, n) == "l" and _is_digit(_at(s, i + 3, n)):
			j = i + 3
			while j < n and _is_digit(s[j]):
				j += 1
			if not _is_ident_part(_at(s, j, n)):
				_add(tokens, s, anchor_state, "VEL_REF", s.substr(i, j - i), start_line, start_col, i, j)
				col += j - i; i = j; continue

		# rgba reference (rgba + digit)
		if ch == "r" and _at(s, i + 1, n) == "g" and _at(s, i + 2, n) == "b" and _at(s, i + 3, n) == "a" and _is_digit(_at(s, i + 4, n)):
			j = i + 4
			while j < n and _is_digit(s[j]):
				j += 1
			if not _is_ident_part(_at(s, j, n)):
				_add(tokens, s, anchor_state, "RGBA_REF", s.substr(i, j - i), start_line, start_col, i, j)
				col += j - i; i = j; continue

		# mesh reference (mesh + digit)
		if ch == "m" and _at(s, i + 1, n) == "e" and _at(s, i + 2, n) == "s" and _at(s, i + 3, n) == "h" and _is_digit(_at(s, i + 4, n)):
			j = i + 4
			while j < n and _is_digit(s[j]):
				j += 1
			if not _is_ident_part(_at(s, j, n)):
				_add(tokens, s, anchor_state, "MESH_REF", s.substr(i, j - i), start_line, start_col, i, j)
				col += j - i; i = j; continue

		# hex color literal (#) — only emit for total length 4/7/9
		if ch == "#":
			j = i + 1
			while j < n and _is_hex(s[j]):
				j += 1
			var hex_len := j - i
			if hex_len == 4 or hex_len == 7 or hex_len == 9:
				_add(tokens, s, anchor_state, "HEX", s.substr(i, hex_len), start_line, start_col, i, j)
				col += hex_len; i = j; continue
			# else fall through ('#' matches no later rule -> final error)

		# arrow function () => expr
		if ch == "(" and _at(s, i + 1, n) == ")":
			j = i + 2
			while j < n and (s[j] == " " or s[j] == "\t"):
				j += 1
			if _at(s, j, n) == "=" and _at(s, j + 1, n) == ">":
				j += 2
				while j < n and (s[j] == " " or s[j] == "\t"):
					j += 1
				var paren_depth := 0
				var bracket_depth := 0
				var brace_depth := 0
				var expr_start := j
				while j < n:
					var c := s[j]
					if c == "/" and _at(s, j + 1, n) == "/":
						while j < n and s[j] != "\n":
							j += 1
						continue
					if c == "/" and _at(s, j + 1, n) == "*":
						var c_start := j
						j += 2
						while j < n and not (s[j] == "*" and _at(s, j + 1, n) == "/"):
							j += 1
						if j >= n:
							return _fail("L003", "Unterminated comment at line %d col %d" % [start_line, start_col], c_start, n, s, tokens)
						j += 2
						continue
					if c == "\"" or c == "'" or c == "`":
						var quote := c
						var s_start := j
						j += 1
						while j < n and s[j] != quote and (quote == "`" or s[j] != "\n"):
							if s[j] == "\\" and j + 1 < n:
								j += 2
							else:
								j += 1
						if j >= n or (quote != "`" and s[j] == "\n"):
							return _fail("L002", "Unterminated string literal at line %d col %d" % [start_line, start_col], s_start, j, s, tokens)
						j += 1
						continue
					if c == "(":
						paren_depth += 1
					elif c == ")":
						if paren_depth == 0 and bracket_depth == 0 and brace_depth == 0:
							break
						if paren_depth > 0:
							paren_depth -= 1
					elif c == "[":
						bracket_depth += 1
					elif c == "]":
						if paren_depth == 0 and bracket_depth == 0 and brace_depth == 0:
							break
						if bracket_depth > 0:
							bracket_depth -= 1
					elif c == "{":
						brace_depth += 1
					elif c == "}":
						if paren_depth == 0 and bracket_depth == 0 and brace_depth == 0:
							break
						if brace_depth > 0:
							brace_depth -= 1
					elif paren_depth == 0 and bracket_depth == 0 and brace_depth == 0 and (c == "," or c == ";" or c == "\n"):
						break
					j += 1
				var expr := s.substr(expr_start, j - expr_start).strip_edges()
				_add(tokens, s, anchor_state, "FUNC", expr, start_line, start_col, i, j)
				col += j - i; i = j; continue
			# else fall through: '(' handled by single-char punctuation below

		# leading-dot number .D
		if ch == "." and _is_digit(_at(s, i + 1, n)):
			j = i + 1
			while j < n and _is_digit(s[j]):
				j += 1
			_add(tokens, s, anchor_state, "NUMBER", s.substr(i, j - i), start_line, start_col, i, j)
			col += j - i; i = j; continue

		# single-char punctuation
		var punct: String = _SINGLE.get(ch, "")
		if punct != "":
			_add(tokens, s, anchor_state, punct, ch, start_line, start_col, i, i + 1)
			i += 1; col += 1; continue

		# triple-quoted string """ ... """ (checked before single quotes)
		if ch == '"' and _at(s, i + 1, n) == '"' and _at(s, i + 2, n) == '"':
			j = i + 3
			while j < n - 2:
				if s[j] == '"' and s[j + 1] == '"' and s[j + 2] == '"':
					break
				if s[j] == "\n":
					line += 1; col = 0
				j += 1
			if j >= n - 2 or not (_at(s, j, n) == '"' and _at(s, j + 1, n) == '"' and _at(s, j + 2, n) == '"'):
				return _fail("L002", "Unterminated triple-quoted string at line %d col %d" % [start_line, start_col], i, n, s, tokens)
			var tri_content := s.substr(i + 3, j - (i + 3))
			_add(tokens, s, anchor_state, "STRING", tri_content, start_line, start_col, i, j + 3)
			var clines := tri_content.split("\n")
			if clines.size() > 1:
				col = clines[clines.size() - 1].to_utf16_buffer().size() / 2 + 4  # +3 closing """ +1 next char
			else:
				col += s.substr(i, j - i + 3).to_utf16_buffer().size() / 2
			i = j + 3; continue

		# single/double quoted string (escapes consume 2 chars, NOT decoded)
		if ch == '"' or ch == "'":
			var quote := ch
			j = i + 1
			while j < n and s[j] != quote and s[j] != "\n":
				if s[j] == "\\" and j + 1 < n:
					j += 2
				else:
					j += 1
			if j >= n or s[j] == "\n":
				return _fail("L002", "Unterminated string literal at line %d col %d" % [line, col], i, j, s, tokens)
			var str_content := s.substr(i + 1, j - (i + 1))
			_add(tokens, s, anchor_state, "STRING", str_content, start_line, start_col, i, j + 1)
			col += s.substr(i, j - i + 1).to_utf16_buffer().size() / 2; i = j + 1; continue

		# number D...
		if _is_digit(ch):
			j = i
			while j < n and _is_digit(s[j]):
				j += 1
			if _at(s, j, n) == "." and _is_digit(_at(s, j + 1, n)):
				j += 1
				while j < n and _is_digit(s[j]):
					j += 1
			_add(tokens, s, anchor_state, "NUMBER", s.substr(i, j - i), start_line, start_col, i, j)
			col += j - i; i = j; continue

		# identifier / keyword
		if _is_letter(ch) or ch == "_":
			j = i
			while j < n and _is_ident_part(s[j]):
				j += 1
			var lexeme := s.substr(i, j - i)
			var kw: String = KEYWORDS.get(lexeme, "")
			_add(tokens, s, anchor_state, kw if kw != "" else "IDENT", lexeme, start_line, start_col, i, j)
			col += j - i; i = j; continue

		# anything else
		return _fail("L001", "Unexpected character '%s' at line %d col %d" % [ch, line, col], i, i + 1, s, tokens)

	_add(tokens, s, anchor_state, "EOF", "", line, col, n, n)
	return tokens
