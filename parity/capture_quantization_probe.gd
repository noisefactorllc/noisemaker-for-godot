extends SceneTree
# Measures nm_backend._capture_byte (the quantizer used by _snapshot_surface)
# across a value sweep and emits "QUANT <i> <byte>" lines. The pytest wrapper
# judges the bytes against a Python transliteration of the reference capture
# spec (JS Math.round(v*255): half-up, clamped to [0,255]).
func _init():
	var Backend = preload("res://addons/noisemaker/runtime/nm_backend.gd")
	for i in range(0, 20001):
		var v := float(i) / 20000.0
		var got: int = Backend._capture_byte(v)
		print("QUANT %d %d" % [i, got])
	# Out-of-range saturation. The reference clamps AFTER rounding
	# (Math.max(0, Math.min(255, Math.round(v*255)))), so values above 1.0 must
	# saturate to 255, not wrap or collapse to 0.
	var edges := [
		-INF, -1.0, -0.5, -0.002, 0.0, 0.0019, 1.0, 1.001, 1.5, 2.0, 255.0,
		1e15, 3.617008641903834e16, 1e20, INF, NAN,
	]
	for i in range(edges.size()):
		print("QUANT_EDGE %d %d" % [i, Backend._capture_byte(edges[i])])
	quit(0)
