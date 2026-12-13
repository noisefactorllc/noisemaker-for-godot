# discrete_int.gd — 2.x exact f32 discrete integer coercion and validation.
#
# Ports shaders/src/lang/discrete-int.js:
#   - Exact representable f32 integer limit: |v| < 2^24 (16777216)
#   - Authored numeric inputs are checked before clamping; evaluated frame
#     values are checked after rounding and clamping because only the clamped
#     result is uploaded.
#   - Canonical JS Math.round tie-breaking toward +infinity:
#       -2.5 -> -2, 2.5 -> 3, -0.5 -> 0, -0.0 -> 0
#   - Clamp into valid discrete [min, max] after rounding.
extends RefCounted

const DISCRETE_INT_LIMIT: int = 16777216  # 2^24

static func is_finite_number(v) -> bool:
	if typeof(v) == TYPE_INT:
		return true
	if typeof(v) == TYPE_FLOAT:
		return not is_nan(v) and not is_inf(v)
	return false

static func is_valid_discrete_int_bound(v) -> bool:
	if not is_finite_number(v):
		return false
	var f := float(v)
	if floor(f) != f:
		return false
	return abs(f) < float(DISCRETE_INT_LIMIT)

# JS Math.round(x) in binary64 float without int64 overflow on large magnitudes
# (NOT floor(x + 0.5), which rounds 0.49999999999999994 up to 1).
static func _round_discrete_float(v: float) -> float:
	if v == 0.0:
		return 0.0
	var f: float = floor(v)
	var r: float = (f + 1.0) if (v - f) >= 0.5 else f
	return 0.0 if r == 0.0 else r

# JS Math.round(x): exact binary64 round half toward +infinity, normalizing -0 to 0.
static func round_discrete_canonical(v: float) -> int:
	return int(_round_discrete_float(v))

static func coerce_discrete_int(raw, min_val = null, max_val = null,
		validate_clamped_result: bool = false) -> Dictionary:
	if not is_finite_number(raw):
		return {"ok": false, "reason": "non-finite", "value": null, "rounded": null, "out_of_range": false}
	var f := float(raw)
	var rounded_f := _round_discrete_float(f)
	if not validate_clamped_result and (abs(f) >= float(DISCRETE_INT_LIMIT) or abs(rounded_f) >= float(DISCRETE_INT_LIMIT)):
		return {"ok": false, "reason": "out-of-exact-range", "value": null, "rounded": null, "out_of_range": false}
	var clamped_f := rounded_f
	if is_valid_discrete_int_bound(min_val) and clamped_f < float(min_val):
		clamped_f = float(min_val)
	if is_valid_discrete_int_bound(max_val) and clamped_f > float(max_val):
		clamped_f = float(max_val)
	if abs(clamped_f) >= float(DISCRETE_INT_LIMIT):
		return {"ok": false, "reason": "out-of-exact-range", "value": null, "rounded": null, "out_of_range": false}
	if clamped_f == 0.0:
		clamped_f = 0.0
	var clamped := int(clamped_f)
	var out_of_range := clamped_f != rounded_f
	var rounded = int(rounded_f) if abs(rounded_f) < 9007199254740992.0 else rounded_f
	return {"ok": true, "reason": "", "value": clamped, "rounded": rounded, "out_of_range": out_of_range}
