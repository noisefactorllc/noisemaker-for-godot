# view_context.gd — the view globals every effect pass receives.
#
# Ports the reference's ViewContext (shaders/src/renderer/view-context.js) for
# the program camera: the graph's camera fields, each field that is not given
# at its default, pos [0, 0, 5], target [0, 0, 0], up [0, 1, 0], fov 60,
# height 2, near 0.1, far 1000 (camera-contract.js CAMERA_FIELDS). The matrices follow the reference's own
# arithmetic (scene/linalg.js, scene/math.js): each entry is computed in double
# precision and stored as float32, as the reference stores into a
# Float32Array. The runtime draws in GL clip space and flips once at present,
# so the projection is the reference's webgl2 variant.
#
# Matrices are column-major arrays of 16 floats, as GLSL's mat4 reads them.
extends RefCounted

const CAMERA_POS := [0.0, 0.0, 5.0]
const CAMERA_TARGET := [0.0, 0.0, 0.0]
const CAMERA_UP := [0.0, 1.0, 0.0]
const CAMERA_FOV := 60.0
const CAMERA_HEIGHT := 2.0
const CAMERA_NEAR := 0.1
const CAMERA_FAR := 1000.0

const NAMES := [
	"viewMatrix", "projectionMatrix", "inverseViewProjection", "viewPosition",
	"viewNear", "viewFar", "viewTanHalfFov", "viewOrthoHeight",
]

# math.js degToRad: deg * Math.PI / 180, in that order.
static func _deg_to_rad(deg: float) -> float:
	return deg * PI / 180.0

static func _f32(x: float) -> float:
	return PackedFloat32Array([x])[0]

static func _store(values: Array) -> Array:
	var out := []
	for v in values:
		out.append(_f32(float(v)))
	return out

static func _identity() -> Array:
	return [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]

static func _normalize3(vx: float, vy: float, vz: float) -> Array:
	var sq := vx * vx + vy * vy + vz * vz
	if sq > 0.0 and is_finite(sq):
		var inv := 1.0 / sqrt(sq)
		return [vx * inv, vy * inv, vz * inv]
	var m: float = max(abs(vx), max(abs(vy), abs(vz)))
	if m == 0.0 or not is_finite(m):
		return [0.0, 0.0, 0.0]
	var sx := vx / m
	var sy := vy / m
	var sz := vz / m
	var length := sqrt(sx * sx + sy * sy + sz * sz)
	if length > 0.0:
		return [sx / length, sy / length, sz / length]
	return [0.0, 0.0, 0.0]

# math.js viewUp: the up direction the view matrix uses. A zero up stands for
# +Y. A view that runs exactly along up takes -Z looking down and +Z looking
# up; when up lies along Z, it takes +Y instead.
static func _view_up(eye: Array, center: Array, up: Array) -> Array:
	var e0: float = _f32(float(eye[0]))
	var e1: float = _f32(float(eye[1]))
	var e2: float = _f32(float(eye[2]))
	var c0: float = _f32(float(center[0]))
	var c1: float = _f32(float(center[1]))
	var c2: float = _f32(float(center[2]))
	var u0: float = _f32(float(up[0]))
	var u1: float = _f32(float(up[1]))
	var u2: float = _f32(float(up[2]))
	var f32_valid: bool = is_finite(e0) and is_finite(e1) and is_finite(e2) \
		and is_finite(c0) and is_finite(c1) and is_finite(c2) \
		and is_finite(u0) and is_finite(u1) and is_finite(u2)
	var fx: float
	var fy: float
	var fz: float
	var ux: float
	var uy: float
	var uz: float
	if f32_valid:
		fx = c0 - e0
		fy = c1 - e1
		fz = c2 - e2
		ux = u0
		uy = u1
		uz = u2
	else:
		fx = float(center[0]) - float(eye[0])
		fy = float(center[1]) - float(eye[1])
		fz = float(center[2]) - float(eye[2])
		if not is_finite(fx) or not is_finite(fy) or not is_finite(fz):
			var scale: float = max(
				max(abs(float(eye[0])), max(abs(float(eye[1])), abs(float(eye[2])))),
				max(abs(float(center[0])), max(abs(float(center[1])), abs(float(center[2]))))
			)
			if scale > 0.0 and is_finite(scale):
				fx = (float(center[0]) / scale) - (float(eye[0]) / scale)
				fy = (float(center[1]) / scale) - (float(eye[1]) / scale)
				fz = (float(center[2]) / scale) - (float(eye[2]) / scale)
		ux = float(up[0])
		uy = float(up[1])
		uz = float(up[2])
	var given: bool = ux != 0.0 or uy != 0.0 or uz != 0.0
	if not given:
		ux = 0.0
		uy = 1.0
		uz = 0.0
	var sfx: float = fx
	var sfy: float = fy
	var sfz: float = fz
	var sux: float = ux
	var suy: float = uy
	var suz: float = uz
	if not f32_valid:
		var f_max: float = max(abs(fx), max(abs(fy), abs(fz)))
		if f_max > 0.0 and is_finite(f_max):
			sfx = fx / f_max
			sfy = fy / f_max
			sfz = fz / f_max
		var u_max: float = max(abs(ux), max(abs(uy), abs(uz)))
		if u_max > 0.0 and is_finite(u_max):
			sux = ux / u_max
			suy = uy / u_max
			suz = uz / u_max
	var cx: float = sfy * suz - sfz * suy
	var cy: float = sfz * sux - sfx * suz
	var cz: float = sfx * suy - sfy * sux
	var along_up: bool = cx == 0.0 and cy == 0.0 and cz == 0.0 \
		and (sfx != 0.0 or sfy != 0.0 or sfz != 0.0)
	if not along_up:
		if given:
			return [float(up[0]), float(up[1]), float(up[2])]
		return [0.0, 1.0, 0.0]
	var along_z: bool = sux == 0.0 and suy == 0.0
	var dot: float = sfx * sux + sfy * suy + sfz * suz
	return [0.0, 1.0 if along_z else 0.0, 0.0 if along_z else (-1.0 if dot < 0.0 else 1.0)]

# math.js lookAtMatrix: linalg.js mat4.lookAt with the up resolved through
# viewUp().
static func look_at(eye: Array, center: Array, up: Array) -> Array:
	var resolved_up := _view_up(eye, center, up)
	var zx: float = eye[0] - center[0]
	var zy: float = eye[1] - center[1]
	var zz: float = eye[2] - center[2]
	if abs(zx) < 1e-6 and abs(zy) < 1e-6 and abs(zz) < 1e-6:
		return _identity()
	var z := _normalize3(zx, zy, zz)
	zx = z[0]
	zy = z[1]
	zz = z[2]
	var ux: float = resolved_up[0]
	var uy: float = resolved_up[1]
	var uz: float = resolved_up[2]
	var x := _normalize3(uy * zz - uz * zy, uz * zx - ux * zz, ux * zy - uy * zx)
	var xx: float = x[0]
	var xy: float = x[1]
	var xz: float = x[2]
	var y := _normalize3(zy * xz - zz * xy, zz * xx - zx * xz, zx * xy - zy * xx)
	var yx: float = y[0]
	var yy: float = y[1]
	var yz: float = y[2]
	return _store([
		xx, yx, zx, 0.0,
		xy, yy, zy, 0.0,
		xz, yz, zz, 0.0,
		-(xx * eye[0] + xy * eye[1] + xz * eye[2]),
		-(yx * eye[0] + yy * eye[1] + yz * eye[2]),
		-(zx * eye[0] + zy * eye[1] + zz * eye[2]),
		1.0,
	])

# linalg.js mat4.perspective (math.js perspectiveMatrix), finite far.
static func perspective(fov_deg: float, aspect: float, near: float, far: float) -> Array:
	var f := 1.0 / tan(_deg_to_rad(fov_deg) / 2.0)
	var out := []
	out.resize(16)
	out.fill(0.0)
	out[0] = f / aspect
	out[5] = f
	out[11] = -1.0
	var inv := 1.0 / (near - far)
	var m10 := (far + near) * inv
	out[10] = m10 if is_finite(m10) else far * inv + near * inv
	var m14 := 2.0 * far * near * inv
	out[14] = m14 if is_finite(m14) else 2.0 * near * (far * inv)
	return _store(out)

# math.js tileFrustumMatrix: the tile's sub-frustum of the full image's
# perspective. tile = {x, y, width, height, fullWidth, fullHeight}, with x, y
# the tile's bottom-left pixel offset into the full image.
static func tile_frustum(fov_deg: float, near: float, far: float, tile: Dictionary) -> Array:
	var top := near * tan(_deg_to_rad(fov_deg) * 0.5)
	var right := top * (float(tile["fullWidth"]) / float(tile["fullHeight"]))
	var left := -right + 2.0 * right * (float(tile["x"]) / float(tile["fullWidth"]))
	var tile_right := -right + 2.0 * right * ((float(tile["x"]) + float(tile["width"])) / float(tile["fullWidth"]))
	var bottom := -top + 2.0 * top * (float(tile["y"]) / float(tile["fullHeight"]))
	var tile_top := -top + 2.0 * top * ((float(tile["y"]) + float(tile["height"])) / float(tile["fullHeight"]))
	var rl := 1.0 / (tile_right - left)
	var tb := 1.0 / (tile_top - bottom)
	var nf := 1.0 / (near - far)
	var m8 := (tile_right + left) * rl
	var m9 := (tile_top + bottom) * tb
	var m10 := (far + near) * nf
	var out := []
	out.resize(16)
	out.fill(0.0)
	out[0] = 2.0 * near * rl
	out[5] = 2.0 * near * tb
	out[8] = m8 if is_finite(m8) else tile_right * rl + left * rl
	out[9] = m9 if is_finite(m9) else tile_top * tb + bottom * tb
	out[10] = m10 if is_finite(m10) else far * nf + near * nf
	out[11] = -1.0
	var m14 := 2.0 * far * near * nf
	out[14] = m14 if is_finite(m14) else 2.0 * near * (far * nf)
	return _store(out)

# linalg.js mat4.multiply: out = a * b.
static func multiply(a: Array, b: Array) -> Array:
	var out := []
	out.resize(16)
	for col in 4:
		for row in 4:
			out[col * 4 + row] = a[row] * b[col * 4] + a[4 + row] * b[col * 4 + 1] \
				+ a[8 + row] * b[col * 4 + 2] + a[12 + row] * b[col * 4 + 3]
	return _store(out)

# linalg.js mat4.invert (Gauss-Jordan with partial pivoting); all zeros when
# the matrix has no finite inverse, as ViewContext.latch writes then.
static func invert(a: Array) -> Array:
	var zero := []
	zero.resize(16)
	zero.fill(0.0)
	for v in a:
		if not is_finite(float(v)):
			return zero
	var m := []
	m.resize(32)
	for row in 4:
		for col in 8:
			m[row * 8 + col] = float(a[col * 4 + row]) if col < 4 else (1.0 if col - 4 == row else 0.0)
	for col in 4:
		var pivot := col
		for row in range(col + 1, 4):
			if abs(m[row * 8 + col]) > abs(m[pivot * 8 + col]):
				pivot = row
		if m[pivot * 8 + col] == 0.0 or not is_finite(m[pivot * 8 + col]):
			return zero
		if pivot != col:
			for j in 8:
				var v = m[pivot * 8 + j]
				m[pivot * 8 + j] = m[col * 8 + j]
				m[col * 8 + j] = v
		var factor: float = m[col * 8 + col]
		for j in 8:
			m[col * 8 + j] /= factor
		for row in 4:
			if row != col:
				var scale: float = m[row * 8 + col]
				for j in 8:
					m[row * 8 + j] -= scale * m[col * 8 + j]
	var out := []
	out.resize(16)
	for row in 4:
		for col in 4:
			var val: float = m[row * 8 + col + 4]
			if not is_finite(_f32(val)):
				return zero
			out[col * 4 + row] = val
	return _store(out)

# view-context.js resolveTile: null (an empty Dictionary) for the full frame.
static func resolve_tile(width: int, height: int, tile_offset: Vector2, full_resolution: Vector2i) -> Dictionary:
	if not is_finite(tile_offset.x) or not is_finite(tile_offset.y):
		return {}
	if full_resolution == Vector2i.ZERO or width <= 0 or height <= 0:
		return {}
	if full_resolution.x <= 0 or full_resolution.y <= 0:
		return {}
	if tile_offset.x == 0.0 and tile_offset.y == 0.0 and full_resolution.x == width and full_resolution.y == height:
		return {}
	return {
		"x": tile_offset.x, "y": tile_offset.y, "width": width, "height": height,
		"fullWidth": full_resolution.x, "fullHeight": full_resolution.y,
	}

# ViewContext.latch then writeGlobals(globals, 'webgl2'), as a Dictionary of
# uniform name to float values.
static func view_globals(width: int, height: int, tile_offset: Vector2, full_resolution: Vector2i,
		camera: Dictionary = {}) -> Dictionary:
	var pos: Array = _vec3(camera.get("pos"), CAMERA_POS)
	var target: Array = _vec3(camera.get("target"), CAMERA_TARGET)
	var up: Array = _vec3(camera.get("up"), CAMERA_UP)
	var fov: float = _scalar(camera.get("fov"), CAMERA_FOV)
	var ortho_height: float = _scalar(camera.get("height"), CAMERA_HEIGHT)
	var near: float = _scalar(camera.get("near"), CAMERA_NEAR)
	var far: float = _scalar(camera.get("far"), CAMERA_FAR)
	var tile := resolve_tile(width, height, tile_offset, full_resolution)
	var frame_aspect := float(width) / float(height) if width > 0 and height > 0 else 1.0
	var view := look_at(pos, target, up)
	var projection: Array
	if tile.is_empty():
		projection = perspective(fov, frame_aspect, near, far)
	else:
		projection = tile_frustum(fov, near, far, tile)
	var view_projection := multiply(projection, view)
	return {
		"viewMatrix": view,
		"projectionMatrix": projection,
		"inverseViewProjection": invert(view_projection),
		"viewPosition": pos.duplicate(),
		"viewNear": [near],
		"viewFar": [far],
		"viewTanHalfFov": [tan(_deg_to_rad(fov) * 0.5)],
		"viewOrthoHeight": [ortho_height],
	}

static func _vec3(value, fallback: Array) -> Array:
	if value is Array and value.size() == 3:
		return [float(value[0]), float(value[1]), float(value[2])]
	return fallback.duplicate()

static func _scalar(value, fallback: float) -> float:
	return float(value) if (value is float or value is int) else fallback
