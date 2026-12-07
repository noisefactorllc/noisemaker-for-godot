# nm_hash.gd — bit-exact 2.x shared hash library and shader #include helpers.
#
# Ports shaders/shared/hash.glsl (all 14 nm_* primitives) to GDScript 64-bit
# integer arithmetic masked to exact unsigned 32-bit values, plus allowlisted
# shared shader include validation, expansion, and nm-include-v1 digesting.
extends RefCounted

const U32_MASK: int = 0xFFFFFFFF
const INV_U32_MAX: float = 1.0 / 4294967296.0
const MAX_INCLUDE_DEPTH: int = 8
const SHARED_PREFIX := "shared/"
const LEGACY_INCLUDE_PREFIX := "include/"

# --- unsigned 32-bit helpers -------------------------------------------------

static func _u32(v: int) -> int:
	return v & U32_MASK

static func _i32(v: int) -> int:
	var u := v & U32_MASK
	return u - 0x100000000 if (u & 0x80000000) != 0 else u

static func _mul32(a: int, b: int) -> int:
	return ((a & U32_MASK) * (b & U32_MASK)) & U32_MASK

static func _add32(a: int, b: int) -> int:
	return ((a & U32_MASK) + (b & U32_MASK)) & U32_MASK

static func _f32(v: float) -> float:
	var arr := PackedFloat32Array([v])
	return float(arr[0])

static func _float_to_u32_bits(v: float) -> int:
	var arr := PackedFloat32Array([v])
	var bytes := arr.to_byte_array()
	return bytes.decode_u32(0) & U32_MASK

# --- 14 bit-exact nm_* primitives (matching shaders/shared/hash.glsl) --------

static func nm_hash_u32(x: int) -> int:
	var state := _add32(_mul32(x, 747796405), 2891336453)
	var shift := ((state >> 28) & 0xF) + 4
	var word := _mul32(((state >> shift) ^ state) & U32_MASK, 277803737)
	return ((word >> 22) ^ word) & U32_MASK

static func nm_hash_uvec2(v0: int, v1: int) -> int:
	return nm_hash_u32(_u32(v0) ^ nm_hash_u32(v1))

static func nm_hash_uvec3(v0: int, v1: int, v2: int) -> int:
	return nm_hash_u32(_u32(v0) ^ nm_hash_u32(_u32(v1) ^ nm_hash_u32(v2)))

static func nm_hash_uvec4(v0: int, v1: int, v2: int, v3: int) -> int:
	return nm_hash_u32(_u32(v0) ^ nm_hash_u32(_u32(v1) ^ nm_hash_u32(_u32(v2) ^ nm_hash_u32(v3))))

static func nm_pcg3d(x: int, y: int, z: int) -> Array:
	var vx := _add32(_mul32(x, 1664525), 1013904223)
	var vy := _add32(_mul32(y, 1664525), 1013904223)
	var vz := _add32(_mul32(z, 1664525), 1013904223)
	vx = _add32(vx, _mul32(vy, vz))
	vy = _add32(vy, _mul32(vz, vx))
	vz = _add32(vz, _mul32(vx, vy))
	vx = (vx ^ (vx >> 16)) & U32_MASK
	vy = (vy ^ (vy >> 16)) & U32_MASK
	vz = (vz ^ (vz >> 16)) & U32_MASK
	vx = _add32(vx, _mul32(vy, vz))
	vy = _add32(vy, _mul32(vz, vx))
	vz = _add32(vz, _mul32(vx, vy))
	return [vx, vy, vz]

static func nm_hash_to_unorm(h: int) -> float:
	var top24 := (_u32(h) >> 8) & 0xFFFFFF
	return _f32(float(top24) * _f32(1.0 / 16777216.0))

static func nm_seed_u32(seed_val: int) -> int:
	return _u32(seed_val)

static func nm_rand_u32(seed_val: int, index: int) -> int:
	return nm_hash_uvec2(_u32(seed_val), _u32(index))

static func nm_rand_f32(seed_val: int, index: int) -> float:
	return nm_hash_to_unorm(nm_rand_u32(seed_val, index))

static func nm_lattice_i32(x: float) -> int:
	var xf := _f32(x)
	return _i32(int(floor(xf)))

static func nm_lattice_ivec2(x: float, y: float) -> Array:
	return [nm_lattice_i32(x), nm_lattice_i32(y)]

static func nm_lattice_ivec3(x: float, y: float, z: float) -> Array:
	return [nm_lattice_i32(x), nm_lattice_i32(y), nm_lattice_i32(z)]

static func nm_cell_hash2(ix: int, iy: int, seed_val: int) -> int:
	return nm_hash_uvec3(_u32(ix), _u32(iy), _u32(seed_val))

static func nm_cell_hash3(ix: int, iy: int, iz: int, seed_val: int) -> int:
	return nm_hash_uvec4(_u32(ix), _u32(iy), _u32(iz), _u32(seed_val))

# --- shader include validation, expansion, and digesting ---------------------

static func is_valid_shared_include_path(rel: String) -> bool:
	if rel.is_empty():
		return false
	if not rel.begins_with(SHARED_PREFIX) or not rel.ends_with(".glsl"):
		return false
	if rel.contains("\\") or rel.begins_with("/") or rel.contains("..") or rel.contains("//"):
		return false
	var rest := rel.substr(SHARED_PREFIX.length())
	if rest.is_empty() or rest == ".glsl":
		return false
	for i in range(rest.length()):
		var c := rest[i]
		var ok := (c >= "a" and c <= "z") or (c >= "A" and c <= "Z") or (c >= "0" and c <= "9") or c == "_" or c == "-" or c == "." or c == "/"
		if not ok:
			return false
	return true

static func _compare_utf8_bytes(a, b) -> bool:
	var ab := str(a).to_utf8_buffer()
	var bb := str(b).to_utf8_buffer()
	var n: int = mini(ab.size(), bb.size())
	for i in range(n):
		if ab[i] != bb[i]:
			return ab[i] < bb[i]
	return ab.size() < bb.size()

static func validate_declared_includes(includes) -> Array:
	var errors: Array = []
	if includes == null:
		return errors
	if not (includes is Array):
		errors.append("includes must be an array of shared/*.glsl paths")
		return errors
	var seen := {}
	var prev: String = ""
	var has_prev := false
	for i in range(includes.size()):
		var entry = includes[i]
		if not (entry is String) or not is_valid_shared_include_path(entry):
			errors.append("invalid shader include path '%s'" % str(entry))
			continue
		if seen.has(entry):
			errors.append("duplicate shader include path '%s'" % entry)
		elif has_prev and _compare_utf8_bytes(entry, prev):
			errors.append("includes must be sorted in UTF-8 byte order ('%s' after '%s')" % [entry, prev])
		seen[entry] = true
		prev = entry
		has_prev = true
	return errors

static func _strip_line_comments_and_track_block(raw_line: String, in_block: bool) -> Dictionary:
	var code := ""
	var i := 0
	var n := raw_line.length()
	var in_string := false
	while i < n:
		if in_block:
			var end_idx := raw_line.find("*/", i)
			if end_idx == -1:
				return {"code": code, "in_block": true}
			i = end_idx + 2
			in_block = false
			continue
		var ch := raw_line[i]
		if in_string:
			code += ch
			if ch == "\\" and i + 1 < n:
				code += raw_line[i + 1]
				i += 2
				continue
			if ch == '"':
				in_string = false
			i += 1
			continue
		if ch == '"':
			in_string = true
			code += ch
			i += 1
			continue
		if ch == "/" and i + 1 < n and raw_line[i + 1] == "/":
			break
		if ch == "/" and i + 1 < n and raw_line[i + 1] == "*":
			in_block = true
			i += 2
			continue
		code += ch
		i += 1
	return {"code": code, "in_block": in_block}

static func _parse_include_directive(code_trimmed: String) -> Dictionary:
	var rest := code_trimmed.substr("#include".length()).strip_edges()
	if not rest.begins_with('"'):
		return {"ok": false, "error": "malformed #include directive: %s" % code_trimmed}
	var q2 := rest.find('"', 1)
	if q2 <= 1:
		return {"ok": false, "error": "malformed #include directive: %s" % code_trimmed}
	var trailing := rest.substr(q2 + 1).strip_edges()
	if not trailing.is_empty():
		return {"ok": false, "error": "unexpected trailing tokens after #include directive: %s" % code_trimmed}
	return {"ok": true, "path": rest.substr(1, q2 - 1)}

static func expand_glsl_includes(src: String, shaders_dir: String, allow_legacy: bool = true) -> Dictionary:
	return _expand_recursive(src, shaders_dir, allow_legacy, [], {}, 0)

static func _expand_recursive(src: String, shaders_dir: String, allow_legacy: bool, stack: Array, seen_in_stage: Dictionary, depth: int) -> Dictionary:
	if depth > MAX_INCLUDE_DEPTH:
		return {"ok": false, "error": "shader #include depth exceeds maximum (%d)" % MAX_INCLUDE_DEPTH, "source": "", "included": []}
	var out_lines := PackedStringArray()
	var included: Array = []
	var in_block := false
	for line in src.split("\n"):
		var stripped := _strip_line_comments_and_track_block(line, in_block)
		in_block = stripped["in_block"]
		var code_trimmed := str(stripped["code"]).strip_edges()
		if depth > 0 and (code_trimmed == "#version" or code_trimmed.begins_with("#version ") or code_trimmed.begins_with("#version\t")):
			return {"ok": false, "error": "active #version directive is not allowed in included shader file", "source": "", "included": []}
		if code_trimmed == "#include" or code_trimmed.begins_with("#include ") or code_trimmed.begins_with("#include\t") or code_trimmed.begins_with('#include"') or code_trimmed.begins_with("#include<"):
			var parsed := _parse_include_directive(code_trimmed)
			if not parsed["ok"]:
				return {"ok": false, "error": parsed["error"], "source": "", "included": []}
			var rel: String = parsed["path"]
			var is_shared := is_valid_shared_include_path(rel)
			var is_legacy := allow_legacy and rel.begins_with(LEGACY_INCLUDE_PREFIX) and rel.ends_with(".glsl") and not rel.contains("..") and not rel.contains("\\")
			if not is_shared and not is_legacy:
				return {"ok": false, "error": "disallowed shader #include path '%s'" % rel, "source": "", "included": []}
			if stack.has(rel):
				return {"ok": false, "error": "cyclic shader #include detected: '%s'" % rel, "source": "", "included": []}
			if seen_in_stage.has(rel):
				return {"ok": false, "error": "duplicate shader #include detected: '%s'" % rel, "source": "", "included": []}
			seen_in_stage[rel] = true
			var full_path := shaders_dir + "/" + rel
			var f := FileAccess.open(full_path, FileAccess.READ)
			if f == null:
				return {"ok": false, "error": "missing shader include: %s" % full_path, "source": "", "included": []}
			var body := f.get_as_text()
			f.close()
			var next_stack := stack.duplicate()
			next_stack.append(rel)
			var sub := _expand_recursive(body, shaders_dir, allow_legacy, next_stack, seen_in_stage, depth + 1)
			if not sub["ok"]:
				return sub
			included.append(rel)
			for sub_inc in sub["included"]:
				included.append(sub_inc)
			out_lines.append(sub["source"])
		else:
			out_lines.append(line)
	return {"ok": true, "error": "", "source": "\n".join(out_lines), "included": included}

static func _append_u64be(buf: PackedByteArray, value: int) -> void:
	for shift in [56, 48, 40, 32, 24, 16, 8, 0]:
		buf.append((value >> shift) & 0xFF)

# Canonical stage include digest (shaders/src/portable/includes.js computeStageIncludeDigest):
# SHA-256("nm-include-v1\0" || frame(stage_path) || frame(source_bytes) ||
#         for dep in utf8_sorted(include_bodies): frame(dep_path) || frame(dep_bytes))
# where frame(x) = u64be(x.byteLength) || x.
static func compute_stage_include_digest(stage_path: String, source_bytes: String, include_bodies: Dictionary) -> String:
	var ctx := HashingContext.new()
	ctx.start(HashingContext.HASH_SHA256)
	var header := "nm-include-v1".to_utf8_buffer()
	header.append(0)
	ctx.update(header)
	var sp_bytes := stage_path.to_utf8_buffer()
	var sp_len := PackedByteArray()
	_append_u64be(sp_len, sp_bytes.size())
	ctx.update(sp_len)
	ctx.update(sp_bytes)
	var src_bytes := source_bytes.to_utf8_buffer()
	var src_len := PackedByteArray()
	_append_u64be(src_len, src_bytes.size())
	ctx.update(src_len)
	ctx.update(src_bytes)
	var keys := include_bodies.keys()
	keys.sort_custom(_compare_utf8_bytes)
	for k in keys:
		var path_bytes := str(k).to_utf8_buffer()
		var body_bytes := str(include_bodies[k]).to_utf8_buffer()
		var len_buf := PackedByteArray()
		_append_u64be(len_buf, path_bytes.size())
		ctx.update(len_buf)
		ctx.update(path_bytes)
		var blen_buf := PackedByteArray()
		_append_u64be(blen_buf, body_bytes.size())
		ctx.update(blen_buf)
		ctx.update(body_bytes)
	return ctx.finish().hex_encode()
