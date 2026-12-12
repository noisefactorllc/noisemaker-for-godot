extends RefCounted

# Fixed-step simulation clock (reference shaders/src/runtime/simulation-clock.js).
#
# A simulation advances on a grid of steps over the loop, independent of how
# often the host renders. Each render asks the clock which grid steps came due
# since the previous render: the first render after a reset runs one step, a
# render at the same time runs none, and a loop wrap counts as one more loop.
# A jump larger than the jump limit, or backward in time, starts again from
# the new time with one step.

const STEPS_PER_SECOND := 60
const STEP_EPSILON := 1e-6
const MAX_SAFE_INTEGER := 9007199254740991.0
const MAX_STEPS_PER_LOOP := 2251799813685247

var _n := 1
var _anchored := false
var _seek_pending := false
var _edit_pending := false
var _loops := 0
var _last_time := 0.0
var _last_step := 0
var _steps_since_start := 0


func _init(loop_duration = 10.0) -> void:
	set_loop_duration(loop_duration)
	reset()


static func steps_per_loop_for(loop_duration) -> int:
	if not (loop_duration is float or loop_duration is int):
		return 1
	var duration := float(loop_duration)
	if not is_finite(duration) or duration <= 0.0:
		return 1
	# Math.round: halves round up.
	var n := floorf(STEPS_PER_SECOND * duration + 0.5)
	if not is_finite(n) or n > float(MAX_STEPS_PER_LOOP):
		return MAX_STEPS_PER_LOOP
	return int(n) if n >= 1.0 else 1


static func jump_limit_for(n: int) -> int:
	if n < 1:
		return 1
	return mini(30, int(ceil(n / 2.0)))


func steps_per_loop() -> int:
	return _n


func step_size() -> float:
	return 1.0 / float(_n)


func jump_limit() -> int:
	return jump_limit_for(_n)


# The last grid step run, or null before the first step.
func last_step():
	return _last_step if _anchored else null


func steps_since_start() -> int:
	return _steps_since_start


func start_pending() -> bool:
	return not _anchored


func seek_pending() -> bool:
	return _anchored and _seek_pending


func set_loop_duration(loop_duration) -> void:
	if _anchored:
		_seek_pending = true
	_n = steps_per_loop_for(loop_duration)


func reset() -> void:
	_anchored = false
	_seek_pending = false
	_edit_pending = false
	_loops = 0
	_last_time = 0.0
	_last_step = 0
	_steps_since_start = 0


# Move the clock to `t` without running a step.
func seek(t: float) -> void:
	if not _anchored or not _is_usable_time(t):
		return
	_seek_pending = false
	_loops = 0
	_last_time = t
	_last_step = int(_grid_step(t))


func mark_edit() -> void:
	_edit_pending = true


func clear_edit() -> void:
	_edit_pending = false


func next_step_time(from_time) -> float:
	if not (from_time is float or from_time is int) or not _is_usable_time(float(from_time)):
		return step_time(_last_step + 1 if _anchored else 0)
	return step_time(int(_grid_step(float(from_time))) + 1)


# The grid steps due at render time `t`, in order. `deltaTime` is the
# normalized time since the previous render; a start, a seek and a
# discontinuity report zero.
func advance(t: float, stopped: bool = true) -> Dictionary:
	var result := {"steps": [], "start": false, "discontinuity": false,
		"seek": false, "edit": false, "deltaTime": 0.0}
	if not _is_usable_time(t):
		return result
	var edit := _edit_pending
	_edit_pending = false
	if not _anchored:
		_anchor(t)
		result["start"] = true
		result["steps"].append(_last_step)
		_steps_since_start = 1
		return result
	if _seek_pending:
		seek(t)
		result["seek"] = true
		return result
	var same_time := t <= _last_time and _last_time - t <= STEP_EPSILON / float(_n)
	var loops := _loops + 1 if (not same_time and t < _last_time) else _loops
	var target: float
	if same_time:
		target = float(_loops) * float(_n) + _grid_step(_last_time)
	else:
		target = float(loops) * float(_n) + _grid_step(t)
	var due := target - float(_last_step)
	var delta_time := 0.0 if same_time else float(loops - _loops) + (t - _last_time)
	if not _is_safe_integer(target) or not _is_safe_integer(target + 1.0) \
			or not _is_safe_integer(due) or due < 0.0 or due > float(jump_limit()) \
			or delta_time < 0.0:
		_anchor(t)
		result["discontinuity"] = true
		result["steps"].append(_last_step)
		_steps_since_start = 1
		return result
	if not same_time:
		_loops = loops
		_last_time = t
	result["deltaTime"] = delta_time
	var last_target := int(target)
	for g in range(_last_step + 1, last_target + 1):
		result["steps"].append(g)
	var steps: Array = result["steps"]
	if not steps.is_empty():
		_last_step = steps[steps.size() - 1]
	elif edit and stopped:
		steps.append(_last_step + 1)
		result["edit"] = true
	_steps_since_start += steps.size()
	return result


# The loop time of grid step `g`.
func step_time(g: int) -> float:
	return float(posmod(g, _n)) / float(_n)


func _is_usable_time(t: float) -> bool:
	if not is_finite(t):
		return false
	var step := _grid_step(t)
	return _is_safe_integer(step) and _is_safe_integer(step + 1.0) and _is_safe_integer(step - 1.0)


static func _is_safe_integer(value: float) -> bool:
	return is_finite(value) and value == floorf(value) and absf(value) <= MAX_SAFE_INTEGER


func _grid_step(t: float) -> float:
	return floorf(t * float(_n) + STEP_EPSILON)


func _anchor(t: float) -> void:
	_anchored = true
	_seek_pending = false
	_loops = 0
	_last_time = t
	_last_step = int(_grid_step(t))
