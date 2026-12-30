extends SceneTree


# JSON has one numeric type, so a decoded "size" arrives as a float even when
# the manifest wrote 64: an integral float is the only accepted non-int int.
func _is_integral_size(value) -> bool:
	if value is int:
		return true
	if value is float:
		return value == floor(value)
	return false


func _init() -> void:
	var args := OS.get_cmdline_user_args()
	if args.size() != 1:
		printerr("IMAGE_CONTENT_TEST: expected manifest path")
		quit(1)
		return
	var manifest = JSON.parse_string(FileAccess.get_file_as_string(args[0]))
	if not (manifest is Dictionary):
		printerr("IMAGE_CONTENT_TEST: invalid manifest")
		quit(1)
		return
	# A missing or non-list "entries" checked nothing; an empty one would report
	# PASS with nothing verified. Refuse both instead of passing vacuously, and
	# refuse before the loop so a malformed shape cannot raise inside _init and
	# leave the probe running without ever reaching quit().
	var entries = manifest.get("entries", null)
	if not (entries is Array):
		printerr("IMAGE_CONTENT_TEST: invalid manifest: entries is not a list")
		quit(1)
		return
	if entries.is_empty():
		printerr("IMAGE_CONTENT_TEST: invalid manifest: no entries to check")
		quit(1)
		return

	var blank_fallbacks := {"media": true, "remap": true, "roll": true}
	var failures := []
	for entry in entries:
		if not (entry is Dictionary):
			failures.append("%s is not a request object" % str(entry))
			continue
		var name := str(entry.get("name", ""))
		# int(null) has no constructor and int(4.9) silently truncates, either
		# of which would compare a render against the wrong width.
		var raw_size = entry.get("size", 0)
		if not _is_integral_size(raw_size):
			failures.append("%s size is not an integer: %s" % [name, str(raw_size)])
			continue
		var expected_size := int(raw_size)
		var image := Image.load_from_file(str(entry.get("out", "")))
		if image == null or image.is_empty():
			failures.append("%s did not decode" % name)
			continue
		if image.get_width() != expected_size or image.get_height() != expected_size:
			failures.append("%s dimensions=%dx%d expected=%d" % [
				name, image.get_width(), image.get_height(), expected_size,
			])
			continue

		var first := image.get_pixel(0, 0)
		var varies := false
		var max_rgb := 0.0
		for y in image.get_height():
			for x in image.get_width():
				var pixel := image.get_pixel(x, y)
				max_rgb = max(max_rgb, pixel.r, pixel.g, pixel.b)
				if not pixel.is_equal_approx(first):
					varies = true

		if blank_fallbacks.has(name):
			if max_rgb > 1.0 / 255.0:
				failures.append("%s no-input fallback was not black" % name)
		elif not varies:
			failures.append("%s rendered a constant image" % name)

		if name == "mesh":
			var background := image.get_pixel(0, 0)
			if abs(background.r - 0.1) > 0.02 \
					or abs(background.g - 0.1) > 0.02 \
					or abs(background.b - 0.15) > 0.02:
				failures.append("mesh background clear missing: %s" % background)

	if not failures.is_empty():
		printerr("IMAGE_CONTENT_TEST: FAIL ", failures)
		quit(1)
		return
	print("IMAGE_CONTENT_TEST: PASS entries=", entries.size())
	quit(0)
