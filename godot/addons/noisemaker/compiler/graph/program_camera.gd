# program_camera.gd — the program's one camera. Port of the reference
# compileProgramCamera / compileProgramCameraCall (shaders/src/rendering/scene-compiler.js) and
# CAMERA_FIELDS (shaders/src/scene/camera-contract.js).
#
# compile(validated, std_enums) -> {source, fields, bound} or {error}. The camera comes from the
# program's camera statement (the validator's resolved call), else the default camera. Every
# field takes its literal value, its binding (osc(), midi() or audio(), as a component of a
# vec3 field or as a whole scalar field) or its default. A bound field is evaluated each frame
# by the renderer within its CAMERA_FIELDS range. What is not bound is checked here:
# 0 < fov <= 179, height > 0, 0 < near < far, and pos not equal to target.
extends RefCounted

# name -> [type, default, range min, range max], in the reference's field order.
const CAMERA_FIELDS := {
	"pos": ["vec3", [0.0, 0.0, 5.0], -100.0, 100.0],
	"target": ["vec3", [0.0, 0.0, 0.0], -100.0, 100.0],
	"up": ["vec3", [0.0, 1.0, 0.0], -1.0, 1.0],
	"fov": ["float", 60.0, 1.0, 179.0],
	"height": ["float", 2.0, 0.01, 100.0],
	"near": ["float", 0.1, 0.0001, 10000.0],
	"far": ["float", 1000.0, 0.0001, 10000.0],
}

const DESCRIPTOR_FUNCTION := {"Oscillator": "osc", "Midi": "midi", "Audio": "audio"}
const DESCRIPTOR_DISCRIMINANT := {"Oscillator": "oscType", "Midi": "channel", "Audio": "band"}

class CameraError:
	var message: String
	func _init(m: String) -> void:
		message = m

static func compile(validated: Dictionary, std_enums: Dictionary) -> Dictionary:
	var statement = validated.get("cameraStatement")
	var call = statement.get("call") if statement is Dictionary else null
	var source := "statement"
	if not (call is Dictionary):
		source = "default"
		call = {"type": "Call", "name": "camera", "args": [], "kwargs": {}}
	var compiled = compile_call(call, std_enums)
	if compiled is CameraError:
		return {"error": compiled.message}
	return {"source": source, "fields": compiled["fields"], "bound": compiled["bound"]}

# A camera's literal fields, for a program without a binding: what the renderer views through
# before the first frame evaluates the bound fields.
static func literal_fields(camera: Dictionary) -> Dictionary:
	var out := {}
	var bound: Array = camera.get("bound", []) if camera.get("bound") is Array else []
	var fields: Dictionary = camera.get("fields", {}) if camera.get("fields") is Dictionary else {}
	for name in CAMERA_FIELDS:
		if bound.has(name) or not fields.has(name):
			var fallback = CAMERA_FIELDS[name][1]
			out[name] = fallback.duplicate() if fallback is Array else fallback
		else:
			out[name] = fields[name]
	return out

# The camera rules a whole camera state must hold (reference validateProgramCamera): every
# field finite, 0 < fov <= 179, height > 0, 0 < near < far, pos not equal to target at float32.
static func is_valid_state(state: Dictionary) -> bool:
	for name in ["pos", "target", "up"]:
		var v = state.get(name)
		if not (v is Array) or v.size() != 3:
			return false
		for c in v:
			if not _finite_number(c):
				return false
	for name in ["fov", "height", "near", "far"]:
		if not _finite_number(state.get(name)):
			return false
	if not (state["fov"] > 0 and state["fov"] <= 179) or not (state["height"] > 0):
		return false
	if not (state["near"] > 0) or not (state["far"] > state["near"]):
		return false
	for i in range(3):
		if _f32(float(state["pos"][i])) != _f32(float(state["target"][i])):
			return true
	return false

static func compile_call(call: Dictionary, std_enums: Dictionary):
	var keys := " (expected: %s)" % ", ".join(CAMERA_FIELDS.keys())
	var args = call.get("args")
	if args is Array and args.size() > 0:
		return CameraError.new(_at("%s() takes keyword arguments only; found '%s'%s" % [call.get("name"), _describe_positional(args[0]), keys], _located(args[0], call)))
	var kwargs: Dictionary = call.get("kwargs", {}) if call.get("kwargs") is Dictionary else {}
	for name in kwargs:
		if not CAMERA_FIELDS.has(name):
			return CameraError.new(_at("Unknown keyword '%s' for %s()%s" % [name, call.get("name"), keys], _located(kwargs[name], call)))
	var fields := {}
	var bound: Array = []
	for name in CAMERA_FIELDS:
		var spec: Array = CAMERA_FIELDS[name]
		var at = _located(kwargs.get(name), call)
		if not kwargs.has(name) or kwargs[name] == null:
			fields[name] = spec[1].duplicate() if spec[1] is Array else spec[1]
			continue
		var node = kwargs[name]
		if spec[0] == "vec3":
			var source = node
			if node is Dictionary and node.get("type") == "Call" and node.get("name") == "vec3" and not node.has("kwargs"):
				source = {"type": "ArrayLiteral", "elements": node.get("args", []) if node.get("args") is Array else []}
				if node.has("loc"):
					source["loc"] = node["loc"]
			var value = _lit_value(source, call, std_enums)
			if value is CameraError:
				return value
			if _is_animation_descriptor(value):
				return CameraError.new(_at("camera() %s takes three components; bind a component, as in vec3(0, osc(), 0)" % name, at))
			if not (value is Array) or value.size() != 3:
				return CameraError.new(_at("%s must contain exactly 3 values" % name, at))
			var any_bound := false
			for c in value:
				if _is_animation_descriptor(c):
					any_bound = true
				elif not _finite_number(c):
					return CameraError.new(_at("%s must contain finite numbers, or osc(), midi() or audio() components" % name, at))
			fields[name] = value
			if any_bound:
				bound.push_back(name)
		else:
			var value = _lit_value(node, call, std_enums)
			if value is CameraError:
				return value
			if _is_animation_descriptor(value):
				fields[name] = value
				bound.push_back(name)
				continue
			if not _finite_number(value):
				return CameraError.new(_at("%s must be a finite number" % name, at))
			fields[name] = value
	var literal := func(n: String) -> bool: return not bound.has(n)
	if literal.call("fov") and not (float(fields["fov"]) > 0.0 and float(fields["fov"]) <= 179.0):
		return CameraError.new(_at("fov must be between 0 and 179 degrees", _located(kwargs.get("fov"), call)))
	if literal.call("height") and not (float(fields["height"]) > 0.0):
		return CameraError.new(_at("height must be greater than zero", _located(kwargs.get("height"), call)))
	if literal.call("near") and not (float(fields["near"]) > 0.0):
		return CameraError.new(_at("near must be greater than zero", _located(kwargs.get("near"), call)))
	if literal.call("far") and not (float(fields["far"]) > 0.0):
		return CameraError.new(_at("far must be greater than zero", _located(kwargs.get("far"), call)))
	if literal.call("near") and literal.call("far") and not (float(fields["far"]) > float(fields["near"])):
		var which := "far" if kwargs.has("far") else "near"
		return CameraError.new(_at("far must be greater than near", _located(kwargs.get(which), call)))
	# Compared at float32, as the reference's validateProgramCamera() and lookAtMatrix() do.
	if literal.call("pos") and literal.call("target"):
		var same := true
		for i in range(3):
			if _f32(float(fields["pos"][i])) != _f32(float(fields["target"][i])):
				same = false
		if same:
			var which := "pos" if kwargs.has("pos") else "target"
			return CameraError.new(_at("camera() pos must not equal its target", _located(kwargs.get(which), call)))
	return {"fields": fields, "bound": bound}

static func _f32(x: float) -> float:
	return PackedFloat32Array([x])[0]

static func _finite_number(v) -> bool:
	return (v is float or v is int) and is_finite(float(v))

static func _located(node, fallback):
	return node if node is Dictionary and node.get("loc") is Dictionary else fallback

static func _at(message: String, node) -> String:
	var loc = node.get("loc") if node is Dictionary else null
	var line = loc.get("line", 0) if loc is Dictionary else 0
	var col = loc.get("col", 0) if loc is Dictionary else 0
	return "%s at line %s col %s" % [message, _num(line), _num(col)]

static func _num(v) -> String:
	if v == null:
		return "0"
	if (v is float) and floor(v) == v:
		return str(int(v))
	return str(v)

static func _describe_positional(node) -> String:
	if node == null or not (node is Dictionary):
		return "nothing"
	match str(node.get("type", "")):
		"Number", "Boolean":
			return _js_scalar(node.get("value"))
		"String":
			return "\"%s\"" % str(node.get("value"))
		"ArrayLiteral":
			return "[...]"
		"Object":
			return "{...}"
		"Call":
			return "%s()" % str(node.get("name"))
		"Chain":
			var chain = node.get("chain")
			var head = chain[0].get("name") if chain is Array and chain.size() > 0 and chain[0] is Dictionary else null
			return "%s() chain" % (str(head) if head != null else "a")
		"Read":
			return "read()"
		"Func":
			return "a function"
		"Oscillator":
			return "osc()"
		"Midi":
			return "midi()"
		"Audio":
			return "audio()"
	return str(node.get("type", "a value"))

static func _js_scalar(v) -> String:
	if v is bool:
		return "true" if v else "false"
	if v is float and floor(v) == v and absf(v) < 1e21:
		return str(int(v))
	return str(v)

# A value AST node as a plain value (reference litValue): numbers, strings, booleans and arrays
# as they stand, and osc(), midi() and audio() as their canonical descriptors.
static func _lit_value(node, anchor, std_enums: Dictionary):
	if node == null:
		return null
	var here = _located(node, anchor)
	if not (node is Dictionary):
		return CameraError.new(_at("Unsupported scene value '%s'" % str(node), here))
	match str(node.get("type", "")):
		"Number", "String", "Boolean":
			return node.get("value")
		"ArrayLiteral":
			var out: Array = []
			for element in (node.get("elements", []) if node.get("elements") is Array else []):
				var v = _lit_value(element, here, std_enums)
				if v is CameraError:
					return v
				out.push_back(v)
			return out
		"Oscillator":
			return _canonical_oscillator(node, std_enums)
		"Midi":
			return _canonical_midi(node, std_enums)
		"Audio":
			return _canonical_audio(node, std_enums)
		"Object":
			var obj := {}
			var props: Dictionary = node.get("properties", {}) if node.get("properties") is Dictionary else {}
			for key in props:
				var v = _lit_value(props[key], here, std_enums)
				if v is CameraError:
					return v
				obj[key] = v
			if obj.get("type") is String and DESCRIPTOR_FUNCTION.has(obj["type"]):
				return CameraError.new(_at("%s object literals are invalid; use %s()" % [obj["type"], DESCRIPTOR_FUNCTION[obj["type"]]], here))
			return obj
	return CameraError.new(_at("Unsupported scene value '%s'" % str(node.get("type")), here))

static func _is_animation_descriptor(value) -> bool:
	if not (value is Dictionary) or not (value.get("type") is String):
		return false
	if value["type"] == "Midi" and _finite_number(value.get("zone")):
		return true
	if not DESCRIPTOR_DISCRIMINANT.has(value["type"]):
		return false
	return _finite_number(value.get(DESCRIPTOR_DISCRIMINANT[value["type"]]))

static func _given(node, key: String) -> bool:
	return node.has(key) and node[key] != null

static func _descriptor_number(node, name: String, fallback, descriptor: Dictionary):
	if node == null:
		return fallback
	var fn: String = DESCRIPTOR_FUNCTION[descriptor["type"]]
	if node is Dictionary and node.get("type") == "Number":
		if _finite_number(node.get("value")):
			return node["value"]
		return CameraError.new(_at("%s() %s must be a finite number" % [fn, name], descriptor))
	if node is Dictionary and node.get("type") == "Boolean":
		return 1 if node.get("value") else 0
	return CameraError.new(_at("%s() %s must be a number" % [fn, name], descriptor))

static func _descriptor_integer(node, name: String, fallback, lo: int, hi: int, descriptor: Dictionary):
	var value = _descriptor_number(node, name, fallback, descriptor)
	if value is CameraError:
		return value
	if not _finite_number(value) or floor(float(value)) != float(value) or value < lo or value > hi:
		return CameraError.new(_at("%s() %s must be an integer between %d and %d" % [DESCRIPTOR_FUNCTION[descriptor["type"]], name, lo, hi], descriptor))
	return value

static func _descriptor_percentage(node, name: String, fallback, descriptor: Dictionary):
	var value = _descriptor_number(node, name, fallback, descriptor)
	if value is CameraError:
		return value
	if not _finite_number(value) or value < 0 or value > 1:
		return CameraError.new(_at("%s() %s must be between 0 and 1: min and max are a normalized sub-range of the channel's own range, not values in it" % [DESCRIPTOR_FUNCTION[descriptor["type"]], name], descriptor))
	return value

static func _descriptor_string(node, name: String, descriptor: Dictionary):
	if node == null:
		return null
	if node is Dictionary and node.get("type") == "String" and str(node.get("value", "")).length() > 0:
		return _decode_json_string_literal_content(str(node["value"]))
	return CameraError.new(_at("%s() %s requires a non-empty quoted string" % [DESCRIPTOR_FUNCTION[descriptor["type"]], name], descriptor))

static func _decode_json_string_literal_content(raw: String) -> String:
	var parsed = JSON.parse_string("\"" + raw + "\"")
	return parsed if parsed is String else raw

# The descriptor enum rule (reference lang/descriptorEnums.js resolveDescriptorEnum) against the
# standard enum tables.
static func _descriptor_enum(node, name: String, enum_name: String, descriptor: Dictionary, std_enums: Dictionary):
	var resolved = null
	if node is Dictionary:
		if node.get("type") == "Number":
			resolved = node.get("value") if _finite_number(node.get("value")) else null
		elif node.get("type") == "Member":
			resolved = _enum_number(_std_path(node.get("path"), std_enums))
		elif node.get("type") == "Ident":
			resolved = _enum_number(_std_path([enum_name, node.get("name")], std_enums))
	if resolved != null:
		return resolved
	return CameraError.new(_at("%s() %s must be a %s value" % [DESCRIPTOR_FUNCTION[descriptor["type"]], name, enum_name], descriptor))

static func _std_path(path, std_enums: Dictionary):
	if not (path is Array) or path.is_empty():
		return null
	var cur = std_enums
	for part in path:
		if not (part is String) or not (cur is Dictionary) or not cur.has(part):
			return null
		cur = cur[part]
	return cur

static func _enum_number(resolved):
	if resolved is float or resolved is int:
		return resolved if is_finite(float(resolved)) else null
	if resolved is Dictionary and resolved.get("type") == "Number":
		return resolved.get("value") if _finite_number(resolved.get("value")) else null
	if resolved is Dictionary and resolved.get("type") == "Boolean":
		return 1 if resolved.get("value") else 0
	return null

static func _canonical_oscillator(node: Dictionary, std_enums: Dictionary):
	var out := {"type": "Oscillator"}
	var parts := [
		["oscType", _descriptor_enum(node.get("oscType"), "type", "oscKind", node, std_enums)],
		["min", _descriptor_percentage(node.get("min"), "min", 0, node)],
		["max", _descriptor_percentage(node.get("max"), "max", 1, node)],
		["speed", _descriptor_number(node.get("speed"), "speed", 1, node)],
		["offset", _descriptor_number(node.get("offset"), "offset", 0, node)],
		["seed", _descriptor_number(node.get("seed"), "seed", 1, node)],
	]
	for p in parts:
		if p[1] is CameraError:
			return p[1]
		out[p[0]] = p[1]
	return out

static func _canonical_midi(node: Dictionary, std_enums: Dictionary):
	var mode = 4
	if _given(node, "mode"):
		mode = _descriptor_enum(node["mode"], "mode", "midiMode", node, std_enums)
		if mode is CameraError:
			return mode
	var has_zone := _given(node, "zone")
	var zone = null
	if has_zone:
		zone = _descriptor_enum(node["zone"], "zone", "midiZone", node, std_enums)
		if zone is CameraError:
			return zone
		if zone != 0 and zone != 1:
			return CameraError.new(_at("midi() zone must be a midiZone value", node))
	if has_zone and _given(node, "channel"):
		return CameraError.new(_at("midi() channel and zone are mutually exclusive", node))
	if not has_zone and _given(node, "members"):
		return CameraError.new(_at("midi() members requires zone", node))
	if mode == 7 and not _given(node, "nrpn"):
		return CameraError.new(_at("midi() nrpn mode requires a parameter number", node))
	var out := {"type": "Midi"}
	if not has_zone:
		var channel = _descriptor_integer(node.get("channel"), "channel", 1, 1, 16, node)
		if channel is CameraError:
			return channel
		out["channel"] = channel
	out["mode"] = mode
	if _given(node, "cc") or mode == 5 or mode == 6:
		var cc = _descriptor_integer(node.get("cc"), "cc", 1, 0, 31 if mode == 6 else 127, node)
		if cc is CameraError:
			return cc
		out["cc"] = cc
	if _given(node, "nrpn"):
		var nrpn = _descriptor_integer(node["nrpn"], "nrpn", null, 0, 16382, node)
		if nrpn is CameraError:
			return nrpn
		out["nrpn"] = nrpn
	if has_zone:
		out["zone"] = zone
	if _given(node, "members"):
		var members = _descriptor_integer(node["members"], "members", null, 1, 15, node)
		if members is CameraError:
			return members
		out["members"] = members
	for p in [["min", _descriptor_percentage(node.get("min"), "min", 0, node)],
			["max", _descriptor_percentage(node.get("max"), "max", 1, node)],
			["sensitivity", _descriptor_number(node.get("sensitivity"), "sensitivity", 1, node)]]:
		if p[1] is CameraError:
			return p[1]
		out[p[0]] = p[1]
	for key in ["name", "id"]:
		if _given(node, key):
			var s = _descriptor_string(node[key], key, node)
			if s is CameraError:
				return s
			out[key] = s
	return out

static func _canonical_audio(node: Dictionary, std_enums: Dictionary):
	var out := {"type": "Audio"}
	var band = 0
	if _given(node, "band"):
		band = _descriptor_enum(node["band"], "band", "audioBand", node, std_enums)
		if band is CameraError:
			return band
	out["band"] = band
	for p in [["min", _descriptor_percentage(node.get("min"), "min", 0, node)],
			["max", _descriptor_percentage(node.get("max"), "max", 1, node)]]:
		if p[1] is CameraError:
			return p[1]
		out[p[0]] = p[1]
	if _given(node, "channel"):
		var channel = _descriptor_integer(node["channel"], "channel", null, 1, 32, node)
		if channel is CameraError:
			return channel
		out["channel"] = channel
	for key in ["name", "id"]:
		if _given(node, key):
			var s = _descriptor_string(node[key], key, node)
			if s is CameraError:
				return s
			out[key] = s
	return out
