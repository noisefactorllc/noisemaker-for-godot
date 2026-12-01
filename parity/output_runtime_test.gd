extends SceneTree

const SinkManager := preload("res://addons/noisemaker/runtime/sink.gd")
const FrameExportQueue := preload("res://addons/noisemaker/runtime/frame_export.gd")
const RenderingDeviceFrameExport := preload("res://addons/noisemaker/runtime/rendering_device_frame_export.gd")
const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")


class FakeSink extends RefCounted:
	var configured := []
	var submitted := []
	var closes := 0
	var on_configure := Callable()
	var on_submit := Callable()
	var accept := true
	var defer := false

	func configure(descriptor: Dictionary) -> void:
		configured.append(descriptor)
		if on_configure.is_valid():
			on_configure.call()

	func submit(texture, timestamp: float) -> bool:
		submitted.append([texture, timestamp])
		if on_submit.is_valid():
			on_submit.call()
		return accept

	func defer_render() -> bool:
		return defer

	func close() -> void:
		closes += 1


class FakeCamelSink extends RefCounted:
	var defer := false

	func configure(_descriptor: Dictionary) -> void: pass
	func submit(_texture, _timestamp: float) -> bool: return true
	func deferRender() -> bool: return defer
	func close() -> void: pass


class ReportingSink extends RefCounted:
	var errors := []

	func configure(_descriptor: Dictionary) -> void: pass
	func submit(_texture, _timestamp: float):
		return null
	func onError(error) -> void:
		errors.append(error)
	func close() -> void: pass


class NullDeferSink extends RefCounted:
	var errors := []

	func configure(_descriptor: Dictionary) -> void: pass
	func submit(_texture, _timestamp: float) -> bool: return true
	func defer_render():
		return null
	func onError(error) -> void:
		errors.append(error)
	func close() -> void: pass


class FakeAdapter extends RefCounted:
	var slots := []

	func create_slot(index: int, descriptor: Dictionary):
		var slot := {
			"index": index,
			"descriptor": descriptor,
			"ready": false,
			"frame": null,
			"destroyed": 0,
		}
		slots.append(slot)
		return slot

	func begin(slot: Dictionary, texture, timestamp: float) -> int:
		slot["texture"] = texture
		slot["timestamp"] = timestamp
		slot["ready"] = false
		return OK

	func poll(slot: Dictionary) -> bool:
		return slot["ready"]

	func read(slot: Dictionary):
		return slot["frame"]

	func destroy_slot(slot: Dictionary) -> int:
		slot["destroyed"] += 1
		return OK

	func complete(index: int, frame) -> void:
		slots[index]["frame"] = frame
		slots[index]["ready"] = true


class CallbackTarget extends Node:
	var frames := []

	func receive(frame, timestamp, context) -> void:
		frames.append([frame, timestamp, context])


var _ok := true


func _init() -> void:
	_test_sink_manager()
	_test_sink_reentrant_configuration()
	_test_frame_export_queue()
	_test_frame_export_reentrant_callbacks()
	_test_null_rendering_device_export()
	_test_backend_api()
	_test_sink_error_reporting()
	print("OUTPUT_RUNTIME_TEST: ", "PASS" if _ok else "FAIL")
	quit(0 if _ok else 1)


func _test_sink_manager() -> void:
	var manager = SinkManager.new()
	var descriptor := {
		"width": 16,
		"height": 8,
		"format": "rgba8unorm",
		"colorSpace": "srgb",
		"alphaMode": "straight",
		"fps": 60.0,
	}
	manager.configure(descriptor)

	var first := FakeSink.new()
	var second := FakeSink.new()
	second.accept = false
	var remove_first: Callable = manager.add(first)
	manager.add(second)
	first.on_submit = func(): remove_first.call()

	_expect(first.configured == [descriptor] and second.configured == [descriptor], "late sinks receive the active descriptor")
	manager.submit("frame-a", 12.5)
	_expect(first.submitted.size() == 1 and first.closes == 1, "a sink can remove itself during submission")
	_expect(second.submitted == [["frame-a", 12.5]], "removal does not skip later sinks")
	_expect(manager.stats[second] == {"accepted": 0, "dropped": 1, "failed": 0}, "sink outcomes are counted")

	remove_first.call()
	manager.close()
	manager.close()
	_expect(first.closes == 1 and second.closes == 1, "removal and manager close are idempotent")

	var defer_manager = SinkManager.new()
	var deferring_sink := FakeSink.new()
	var camel_sink := FakeCamelSink.new()
	_expect(not defer_manager.should_defer_render(), "empty sink manager does not defer")
	var remove_deferring: Callable = defer_manager.add(deferring_sink)
	defer_manager.add(camel_sink)
	_expect(not defer_manager.should_defer_render(), "sinks returning false do not defer")
	deferring_sink.defer = true
	_expect(defer_manager.should_defer_render() and defer_manager.shouldDeferRender(), "defer_render returning true defers render")
	deferring_sink.defer = false
	camel_sink.defer = true
	_expect(defer_manager.should_defer_render() and defer_manager.shouldDeferRender(), "deferRender camelCase returning true defers render")
	remove_deferring.call()
	camel_sink.defer = false
	_expect(not defer_manager.should_defer_render(), "cleared sinks do not defer")
	defer_manager.close()
	_expect(not defer_manager.should_defer_render(), "closed manager does not defer")


func _test_sink_reentrant_configuration() -> void:
	var closing_manager = SinkManager.new()
	closing_manager.configure({"width": 16})
	var closing_sink := FakeSink.new()
	closing_sink.on_configure = func(): closing_manager.close()
	var remove_closed: Callable = closing_manager.add(closing_sink)
	_expect(not remove_closed.is_valid() and closing_sink.closes == 1,
		"closing during configure closes the new sink and returns no registration")
	_expect(closing_manager.stats.is_empty() and closing_manager._registrations.is_empty()
		and closing_manager._registrations_by_sink.is_empty(),
		"closing during configure leaves no sink registered")
	closing_sink.on_configure = Callable()

	var duplicate_manager = SinkManager.new()
	duplicate_manager.configure({"width": 16})
	var duplicate_sink := FakeSink.new()
	var entered := [false]
	var nested_removes := []
	duplicate_sink.on_configure = func():
		if not entered[0]:
			entered[0] = true
			nested_removes.append(duplicate_manager.add(duplicate_sink))
	var outer_remove: Callable = duplicate_manager.add(duplicate_sink)
	_expect(not outer_remove.is_valid() and nested_removes.size() == 1
		and nested_removes[0].is_valid() and duplicate_manager.stats.size() == 1,
		"reentrant add during configure registers a sink only once")
	duplicate_manager.close()
	_expect(duplicate_sink.closes == 1, "reentrantly added sink closes once")
	duplicate_sink.on_configure = Callable()


func _test_frame_export_queue() -> void:
	var adapter := FakeAdapter.new()
	var queue = FrameExportQueue.new(adapter, {"slots": 2})
	var received := []
	var descriptor := {
		"width": 4,
		"height": 2,
		"format": "rgba8unorm",
		"colorSpace": "srgb",
		"alphaMode": "straight",
		"fps": 60.0,
	}

	_expect(not queue.enqueue("unconfigured", 0.0, func(_frame, _timestamp, _context): pass), "unconfigured exports drop")
	_expect(queue.configure(descriptor) == OK and queue.available, "queue configures a bounded reusable ring")
	_expect(queue.enqueue("first", 10.0, func(frame, timestamp, context): received.append([frame, timestamp, context]), {"sequence": 1}), "first frame is accepted")
	_expect(queue.enqueue("second", 20.0, func(_frame, _timestamp, _context): pass), "second frame is accepted")
	_expect(not queue.available and not queue.enqueue("overflow", 30.0, func(_frame, _timestamp, _context): pass), "full queue drops without blocking")

	adapter.complete(0, "frame-one")
	queue.poll()
	_expect(received == [["frame-one", 10.0, {"sequence": 1}]], "poll preserves frame metadata and context")
	_expect(queue.available and queue.stats == {"accepted": 2, "dropped": 2, "completed": 1, "failed": 0}, "completed slots are reusable with stable stats")

	queue.close()
	queue.close()
	_expect(adapter.slots[0]["destroyed"] == 1 and adapter.slots[1]["destroyed"] == 1, "queue destroys every slot exactly once")
	_expect(not queue.enqueue("closed", 40.0, func(_frame, _timestamp, _context): pass), "closed queue is terminal")

	var invalid_adapter := FakeAdapter.new()
	var delivery_errors := []
	var invalid_queue = FrameExportQueue.new(invalid_adapter, {
		"slots": 2,
		"onError": func(error): delivery_errors.append(error),
	})
	invalid_queue.configure(descriptor)
	var target := CallbackTarget.new()
	invalid_queue.enqueue("orphaned", 50.0, Callable(target, "receive"))
	target.free()
	invalid_adapter.complete(0, "orphaned-frame")
	invalid_queue.poll()
	_expect(invalid_queue.available and invalid_queue.stats["completed"] == 0 \
		and invalid_queue.stats["failed"] == 1 and delivery_errors == [ERR_INVALID_PARAMETER],
		"a callback invalidated during readback fails delivery without stranding its slot")
	invalid_queue.close()


func _test_frame_export_reentrant_callbacks() -> void:
	var descriptor := {
		"width": 4, "height": 2, "format": "rgba8unorm",
		"colorSpace": "srgb", "alphaMode": "straight", "fps": 60.0,
	}
	var close_adapter := FakeAdapter.new()
	var close_queue = FrameExportQueue.new(close_adapter, {"slots": 2})
	close_queue.configure(descriptor)
	var close_seen := []
	close_queue.enqueue("first", 1.0, func(_frame, _timestamp, _context):
		close_seen.append(close_queue.stats["completed"])
		close_queue.close())
	close_queue.enqueue("second", 2.0, func(_frame, _timestamp, _context): close_seen.append(99))
	close_adapter.complete(0, "first-frame")
	close_adapter.complete(1, "second-frame")
	close_queue.poll()
	_expect(close_seen == [1] and close_queue.stats["completed"] == 1,
		"closing in on_frame counts the delivered frame and stops later slots")

	var reconfigure_adapter := FakeAdapter.new()
	var reconfigure_queue = FrameExportQueue.new(reconfigure_adapter, {"slots": 2})
	reconfigure_queue.configure(descriptor)
	var reconfigure_seen := []
	reconfigure_queue.enqueue("first", 1.0, func(_frame, _timestamp, _context):
		reconfigure_queue.configure(descriptor)
		reconfigure_queue.enqueue("replacement-a", 3.0, func(_a, _b, _c): pass)
		reconfigure_queue.enqueue("replacement-b", 4.0,
			func(_a, _b, _c): reconfigure_seen.append("replacement-b"))
		reconfigure_adapter.complete(2, "replacement-a-frame")
		reconfigure_adapter.complete(3, "replacement-b-frame"))
	reconfigure_queue.enqueue("second", 2.0, func(_frame, _timestamp, _context): reconfigure_seen.append("old-second"))
	reconfigure_adapter.complete(0, "first-frame")
	reconfigure_adapter.complete(1, "second-frame")
	reconfigure_queue.poll()
	_expect(reconfigure_seen.is_empty() and reconfigure_queue.stats["completed"] == 1,
		"reconfiguring in on_frame defers newly queued slots until the next poll")
	reconfigure_queue.close()


func _test_null_rendering_device_export() -> void:
	var adapter = RenderingDeviceFrameExport.new(null)
	var slot = adapter.create_slot(0, {
		"width": 4, "height": 2, "format": "rgba8unorm",
		"colorSpace": "srgb", "alphaMode": "straight", "fps": 60.0,
	})
	var texture := RenderingServer.canvas_item_create()
	_expect(texture.is_valid() and slot is Dictionary, "null-device probe has a valid RID and slot")
	_expect(adapter.begin(slot, texture, 0.0) == ERR_UNAVAILABLE,
		"frame export begin refuses a null RenderingDevice without a script error")
	RenderingServer.free_rid(texture)
	adapter.destroy_slot(slot)


func _test_backend_api() -> void:
	var backend = Backend.new()
	_expect(backend.has_method("add_sink"), "backend exposes sink registration")
	_expect(backend.has_method("should_defer_render") and backend.has_method("shouldDeferRender"), "backend exposes sink deferral queries")
	_expect(backend.has_method("create_frame_export_queue"), "backend exposes asynchronous frame export")
	_expect(backend.has_method("close"), "backend exposes terminal sink cleanup")


func _test_sink_error_reporting() -> void:
	var backend = Backend.new()
	var reporting := ReportingSink.new()
	var silent := FakeSink.new()
	backend.add_sink(reporting)
	backend.add_sink(silent)
	backend.sink_manager.submit("frame-a", 1.0)
	_expect(reporting.errors == ["Sink submit must return a boolean"], "the backend's reporter passes a sink failure to that sink's onError")
	_expect(silent.submitted.size() == 1 and backend.sink_manager.stats[silent] == {"accepted": 1, "dropped": 0, "failed": 0}, "sinks without onError keep the same calls and counters")
	_expect(backend.sink_manager.stats[reporting] == {"accepted": 0, "dropped": 0, "failed": 1}, "a reported failure is still counted as failed")

	var bare := SinkManager.new()
	var unwired := ReportingSink.new()
	bare.add(unwired)
	bare.submit("frame-b", 2.0)
	_expect(unwired.errors.is_empty(), "a manager without a reporter does not call onError")

	var reports := []
	var bare_defer := SinkManager.new({"onError": func(error, sink): reports.append([error, sink])})
	var null_defer := NullDeferSink.new()
	bare_defer.add(null_defer)
	_expect(not bare_defer.should_defer_render(), "a failed defer_render does not defer")
	_expect(reports == [["Sink deferRender must return a boolean", null_defer]], "the manager's reporter receives a failed defer_render with its sink")
	_expect(bare_defer.stats[null_defer] == {"accepted": 0, "dropped": 0, "failed": 1}, "a failed defer_render is counted as failed")

	var defer_backend = Backend.new()
	var aborting_defer := NullDeferSink.new()
	var healthy_defer := FakeSink.new()
	defer_backend.add_sink(aborting_defer)
	defer_backend.add_sink(healthy_defer)
	_expect(not defer_backend.should_defer_render(), "the backend does not defer on a failed defer_render")
	_expect(aborting_defer.errors == ["Sink deferRender must return a boolean"], "the backend's reporter passes a defer failure to that sink's onError")
	_expect(defer_backend.sink_manager.stats[aborting_defer] == {"accepted": 0, "dropped": 0, "failed": 1}, "the backend counts a failed defer_render")
	defer_backend.sink_manager.close()


func _expect(condition: bool, label: String) -> void:
	print(("  ok   " if condition else "  FAIL ") + label)
	if not condition:
		_ok = false
