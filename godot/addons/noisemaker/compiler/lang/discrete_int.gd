# discrete_int.gd — 2.x exact f32 discrete integer coercion and validation.
#
# Ports shaders/src/lang/discrete-int.js:
#   - Exact representable f32 integer limit: |v| < 2^24 (16777216)
#   - Canonical JS Math.round tie-breaking toward +infinity:
#       -2.5 -> -2, 2.5 -> 3, -0.5 -> 0, -0.0 -> 0
#   - Clamp into [min, max] after rounding.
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
	return abs(int(f)) < DISCRETE_INT_LIMIT

# JS Math.round(x): exact binary64 round half toward +infinity (NOT floor(x + 0.5),
# which rounds 0.49999999999999994 up to 1), normalizing -0 to 0.
static func round_discrete_canonical(v: float) -> int:
	if v == 0.0:
		return 0
	var f: float = floor(v)
	var r: int = int(f + 1.0) if (v - f) >= 0.5 else int(f)
	return 0 if r == 0 else r

static func coerce_discrete_int(raw, min_val = null, max_val = null) -> Dictionary:
	if not is_finite_number(raw):
		return {"ok": false, "reason": "non-finite", "value": null, "rounded": null, "out_of_range": false}
	var f := float(raw)
	# Reject huge magnitudes before int conversion to avoid 64-bit overflow.
	if abs(f) >= float(DISCRETE_INT_LIMIT) + 1.0:
		return {"ok": false, "reason": "out-of-exact-range", "value": null, "rounded": null, "out_of_range": false}
	var rounded := round_discrete_canonical(f)
	if abs(rounded) >= DISCRETE_INT_LIMIT:
		return {"ok": false, "reason": "out-of-exact-range", "value": null, "rounded": rounded, "out_of_range": false}
	var clamped = rounded
	var out_of_range := false
	if is_finite_number(min_val) and float(clamped) < float(min_val):
		var mn := float(min_val)
		clamped = int(mn) if floor(mn) == mn else mn
		out_of_range = true
	if is_finite_number(max_val) and float(clamped) > float(max_val):
		var mx := float(max_val)
		clamped = int(mx) if floor(mx) == mx else mx
		out_of_range = true
	return {"ok": true, "reason": "", "value": clamped, "rounded": rounded, "out_of_range": out_of_range}
