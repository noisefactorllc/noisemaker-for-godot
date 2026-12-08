# shaders_pragma.gd — 2.x `shaders` edition pragma parser and helpers.
#
# Supports the 1.x compatibility pragma at all three precisions:
#   - `shaders 1`       -> precision "major", cdnPrefix "/1/"
#   - `shaders 1.0`     -> precision "minor", cdnPrefix "/1.0/"
#   - `shaders 1.0.353` -> precision "patch", cdnPrefix "/1.0.353/"
extends RefCounted

const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
const DEFAULT_ADDON_DIR := "res://addons/noisemaker"
const DEFAULT_LEGACY_BUNDLES_DIR := "res://addons/noisemaker/legacy_shaders"
const ERR_LEGACY_EDITION_UNAVAILABLE := "ERR_LEGACY_EDITION_UNAVAILABLE"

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

static func _dir_exists(path: String) -> bool:
	if path.is_empty():
		return false
	return DirAccess.open(path) != null

static func _validate_shaders_dir(ver: String, shd_dir: String) -> String:
	if shd_dir.is_empty():
		return "Legacy 1.x edition '%s' is missing a matching shadersDir directory" % ver
	if not _dir_exists(shd_dir) or not _dir_exists(shd_dir.path_join("effects")):
		return "Legacy 1.x edition '%s' shadersDir lacks effects/: %s" % [ver, shd_dir]
	return ""

static func _normalize_provider_result(parsed: Dictionary, supplied) -> Dictionary:
	var ver := str(parsed.get("raw", ""))
	var precision := str(parsed.get("precision", ""))
	var cdn_prefix := str(parsed.get("cdnPrefix", ""))
	if supplied is String:
		var root: String = supplied
		var eff_dir := root.path_join("effects")
		if not _dir_exists(eff_dir):
			return {
				"ok": false,
				"code": ERR_LEGACY_EDITION_UNAVAILABLE,
				"error": "Legacy 1.x edition '%s' directory lacks effects/: %s" % [ver, root],
			}
		var shd_dir := root.path_join("shaders")
		var shd_err := _validate_shaders_dir(ver, shd_dir)
		if not shd_err.is_empty():
			return {"ok": false, "code": ERR_LEGACY_EDITION_UNAVAILABLE, "error": shd_err}
		return {
			"ok": true,
			"version": ver,
			"resolvedVersion": ver,
			"noisemakerRevision": "",
			"precision": precision,
			"cdnPrefix": cdn_prefix,
			"addonDir": root,
			"effectsDir": eff_dir,
			"shadersDir": shd_dir,
		}
	if supplied is Dictionary:
		var d: Dictionary = supplied
		var root := str(d.get("root", d.get("bundleDir", d.get("addonDir", ""))))
		var eff_dir := str(d.get("effectsDir", ""))
		var shd_dir := str(d.get("shadersDir", d.get("shadersRoot", "")))
		var has_defs := d.has("definitions") and d["definitions"] is Array
		if not root.is_empty():
			if eff_dir.is_empty():
				eff_dir = root.path_join("effects")
			if shd_dir.is_empty():
				shd_dir = root.path_join("shaders")
		if not has_defs and not _dir_exists(eff_dir):
			return {
				"ok": false,
				"code": ERR_LEGACY_EDITION_UNAVAILABLE,
				"error": "Legacy 1.x edition '%s' provider did not supply a valid effectsDir or definitions" % ver,
			}
		var shd_err := _validate_shaders_dir(ver, shd_dir)
		if not shd_err.is_empty():
			return {"ok": false, "code": ERR_LEGACY_EDITION_UNAVAILABLE, "error": shd_err}
		var out := {
			"ok": true,
			"version": ver,
			"resolvedVersion": str(d.get("resolvedVersion", ver)),
			"noisemakerRevision": str(d.get("noisemakerRevision", "")),
			"precision": precision,
			"cdnPrefix": cdn_prefix,
			"addonDir": root,
			"effectsDir": eff_dir,
			"shadersDir": shd_dir,
		}
		if has_defs:
			out["definitions"] = d["definitions"]
		return out
	return {
		"ok": false,
		"code": ERR_LEGACY_EDITION_UNAVAILABLE,
		"error": "Legacy 1.x edition '%s' provider returned an unsupported descriptor" % ver,
	}

static func _resolve_from_manifest(parsed: Dictionary, bundles_root: String) -> Dictionary:
	var manifest_path := bundles_root.path_join("manifest.json")
	if not FileAccess.file_exists(manifest_path):
		return {}
	var txt := FileAccess.get_file_as_string(manifest_path)
	if txt.is_empty():
		return {}
	var raw_manifest = JSON.parse_string(txt)
	if not (raw_manifest is Dictionary):
		return {}
	var manifest: Dictionary = raw_manifest
	var releases_val = manifest.get("releases")
	if not (releases_val is Dictionary):
		return {}
	var releases: Dictionary = releases_val
	var lines_val = manifest.get("lines")
	var ver := str(parsed.get("raw", ""))
	var target_ver := ""
	if releases.has(ver):
		target_ver = ver
	elif lines_val is Dictionary and (lines_val as Dictionary).has(ver):
		target_ver = str((lines_val as Dictionary)[ver])
	if target_ver.is_empty() or not releases.has(target_ver):
		return {}
	var entry_val = releases[target_ver]
	if not (entry_val is Dictionary):
		return {
			"ok": false,
			"code": ERR_LEGACY_EDITION_UNAVAILABLE,
			"error": "Bundled 1.x manifest entry for '%s' (%s) is invalid" % [ver, target_ver],
		}
	var entry: Dictionary = entry_val
	var rel_path := str(entry.get("path", ""))
	if rel_path.is_empty():
		return {
			"ok": false,
			"code": ERR_LEGACY_EDITION_UNAVAILABLE,
			"error": "Bundled 1.x manifest entry for '%s' (%s) lacks path" % [ver, target_ver],
		}
	var release_dir := bundles_root.path_join(rel_path)
	var eff_dir := release_dir.path_join("effects")
	if not _dir_exists(eff_dir):
		return {
			"ok": false,
			"code": ERR_LEGACY_EDITION_UNAVAILABLE,
			"error": "Bundled 1.x release '%s' at %s is missing effects/" % [target_ver, release_dir],
		}
	var shd_dir := release_dir.path_join("shaders")
	var shd_err := _validate_shaders_dir(ver, shd_dir)
	if not shd_err.is_empty():
		return {"ok": false, "code": ERR_LEGACY_EDITION_UNAVAILABLE, "error": shd_err}
	return {
		"ok": true,
		"version": ver,
		"resolvedVersion": str(entry.get("version", target_ver)),
		"noisemakerRevision": str(entry.get("noisemakerRevision", "")),
		"precision": str(parsed.get("precision", "")),
		"cdnPrefix": str(parsed.get("cdnPrefix", "")),
		"addonDir": release_dir,
		"effectsDir": eff_dir,
		"shadersDir": shd_dir,
	}

# Resolve an authored 1.x edition pin to a pinned definition + shader bundle.
# Preserves authored precision (1, 1.0, 1.0.351, 1.5, 1.5.46); unavailable exact
# releases and incomplete providers always fail closed without relabeling built-ins.
static func resolve_edition_source(parsed: Dictionary, options: Dictionary = {}) -> Dictionary:
	if (parsed.has("ok") and not bool(parsed["ok"])) or int(parsed.get("major", 0)) != 1:
		return {
			"ok": false,
			"code": ERR_LEGACY_EDITION_UNAVAILABLE,
			"error": "Invalid shaders edition pragma",
		}
	var ver := str(parsed.get("raw", ""))
	if ver.is_empty():
		return {
			"ok": false,
			"code": ERR_LEGACY_EDITION_UNAVAILABLE,
			"error": "Invalid shaders edition pragma",
		}
	var precision := str(parsed.get("precision", ""))
	var cdn_prefix := str(parsed.get("cdnPrefix", ""))
	var has_explicit_providers := options.has("legacyProviders")

	# 1. Host-supplied providers (Callable or exact-precision Dictionary).
	if has_explicit_providers:
		var providers = options["legacyProviders"]
		if providers is Callable:
			var cb: Callable = providers
			var res = cb.call(ver, parsed.duplicate(true))
			if res != null:
				return _normalize_provider_result(parsed, res)
		elif providers is Dictionary:
			var pmap: Dictionary = providers
			var entry = null
			if pmap.has(ver):
				entry = pmap[ver]
			elif pmap.has(cdn_prefix):
				entry = pmap[cdn_prefix]
			elif pmap.has("*"):
				entry = pmap["*"]
			if entry is Callable:
				var ecb: Callable = entry
				entry = ecb.call(ver, parsed.duplicate(true))
			if entry != null:
				return _normalize_provider_result(parsed, entry)
		return {
			"ok": false,
			"code": ERR_LEGACY_EDITION_UNAVAILABLE,
			"error": "Legacy 1.x shader edition '%s' (%s) was not supplied by legacyProviders" % [ver, cdn_prefix],
		}

	# 2. Bundled pinned releases (<bundles_root>/manifest.json or <bundles_root>/<exact-version>/).
	var bundles_root := str(options.get("legacyBundlesRoot", DEFAULT_LEGACY_BUNDLES_DIR))
	var from_manifest := _resolve_from_manifest(parsed, bundles_root)
	if not from_manifest.is_empty():
		return from_manifest

	var candidate := bundles_root.path_join(ver)
	if _dir_exists(candidate):
		var eff_dir := candidate.path_join("effects")
		if not _dir_exists(eff_dir):
			return {
				"ok": false,
				"code": ERR_LEGACY_EDITION_UNAVAILABLE,
				"error": "Bundled 1.x edition '%s' at %s is missing effects/" % [ver, candidate],
			}
		var shd_dir := candidate.path_join("shaders")
		var shd_err := _validate_shaders_dir(ver, shd_dir)
		if not shd_err.is_empty():
			return {"ok": false, "code": ERR_LEGACY_EDITION_UNAVAILABLE, "error": shd_err}
		return {
			"ok": true,
			"version": ver,
			"resolvedVersion": ver,
			"noisemakerRevision": "",
			"precision": precision,
			"cdnPrefix": cdn_prefix,
			"addonDir": candidate,
			"effectsDir": eff_dir,
			"shadersDir": shd_dir,
		}

	return {
		"ok": false,
		"code": ERR_LEGACY_EDITION_UNAVAILABLE,
		"error": "Legacy 1.x shader edition '%s' (%s) is not bundled or supplied" % [ver, cdn_prefix],
	}
