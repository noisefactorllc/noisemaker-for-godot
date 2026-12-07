# shaders_pragma.gd — 2.x `shaders` edition pragma parser and helpers.
#
# Supports the 1.x compatibility pragma at all three precisions:
#   - `shaders 1`       -> precision "major", cdnPrefix "/1/"
#   - `shaders 1.0`     -> precision "minor", cdnPrefix "/1.0/"
#   - `shaders 1.0.353` -> precision "patch", cdnPrefix "/1.0.353/"
extends RefCounted

static func _parse_segment(seg: String) -> int:
	if seg.is_empty():
		return -1
	if seg.length() > 1 and seg[0] == "0":
		return -1
	for i in range(seg.length()):
		var c := seg[i]
		if c < "0" or c > "9":
			return -1
	return int(seg)

static func parse_shaders_edition(raw: String) -> Dictionary:
	var s := raw.strip_edges()
	if s.is_empty():
		return {"ok": false, "error": "Expected shaders version (e.g. 1, 1.0, or 1.0.353)"}
	var parts := s.split(".")
	if parts.size() < 1 or parts.size() > 3:
		return {"ok": false, "error": "Invalid shaders version '%s'" % s}
	var nums: Array = []
	for p in parts:
		var n := _parse_segment(p)
		if n < 0:
			return {"ok": false, "error": "Invalid shaders version '%s'" % s}
		nums.append(n)
	var major: int = nums[0]
	if major != 1:
		return {"ok": false, "error": "Unsupported shaders edition '%s' (only 1.x compatibility pragmas are supported)" % s}
	var out := {
		"ok": true,
		"raw": s,
		"major": major,
		"cdnPrefix": "/%s/" % s,
	}
	if nums.size() == 1:
		out["precision"] = "major"
	elif nums.size() == 2:
		out["precision"] = "minor"
		out["minor"] = nums[1]
	else:
		out["precision"] = "patch"
		out["minor"] = nums[1]
		out["patch"] = nums[2]
	return out

static func is_legacy_1x_edition(compilation_result) -> bool:
	if not (compilation_result is Dictionary):
		return false
	var sh = compilation_result.get("shaders")
	return sh is Dictionary and int(sh.get("major", 0)) == 1
