# Shoggoths: little workers who do the Cove's chores where you can see them.
#
# A chore is real work with a place on the board: move an agent stuck on a
# usage limit to an account with usage (medic), sweep a dead arrow or an empty
# frame whose owner is gone (janitor), trim a frame far bigger than what lives
# in it (tidy). Cove.gd finds the chores and queues them here with where they
# are and what to do on arrival; a shoggoth oozes up nearby, walks over, works
# (tentacles) for a moment, then runs the job's callback and melts away.
#
# The art is the shoggoth chibi, cut out of its white page by
# assets/characters/shoggoth/matte.py into one sheet per animation. The sheets
# load straight from the PNGs (Image.load_from_file), so no Godot import step.
extends Node2D

const ShadowUtil := preload("res://scripts/ShadowUtil.gd")

const ART := "res://assets/characters/shoggoth/"
const HEIGHT := 150.0          # world units, feet to the top of her tentacles
const SPEED := 520.0           # world units / s
const SPAWN_DIST := 520.0      # how far from the job a shoggoth oozes up
const MAX_WORKERS := 3
const GROW_S := 0.35           # ooze up / melt away

var _anims := {}               # name -> {frames: [AtlasTexture], fps}
var _queue: Array = []         # [{pos, label, work_s, anim, run: Callable, key}]
var _workers: Array = []       # live Worker nodes
var _keys := {}                # job key -> true while queued or in hand (no duplicates)
var log_path := "/tmp/cove-shoggoths.log"


func _ready() -> void:
	y_sort_enabled = true
	var meta = JSON.parse_string(FileAccess.get_file_as_string(ART + "sheets.json"))
	if not (meta is Dictionary):
		push_warning("shoggoths: no sheets.json; run assets/characters/shoggoth/matte.py")
		return
	for name in meta:
		var m: Dictionary = meta[name]
		var img := Image.load_from_file(ProjectSettings.globalize_path(ART + name + ".png"))
		if img == null or img.is_empty():
			continue
		img.generate_mipmaps()
		var tex := ImageTexture.create_from_image(img)
		var w := int(m["w"])
		var h := int(m["h"])
		var cols := int(m.get("cols", m["frames"]))
		var frames := []
		for k in int(m["frames"]):
			var a := AtlasTexture.new()
			a.atlas = tex
			a.region = Rect2((k % cols) * w, (k / cols) * h, w, h)
			frames.append(a)
		_anims[name] = {"frames": frames, "fps": float(m.get("fps", 25.0))}


func ready_to_work() -> bool:
	return _anims.has("walk")


func busy() -> bool:
	return not _queue.is_empty() or not _workers.is_empty()


# Queue a chore. key keeps the same chore from being queued twice while one is
# on its way. Returns false if it's already in hand.
func add_job(key: String, pos: Vector2, label: String, run: Callable, work_s := 1.2, anim := "tentacles") -> bool:
	if _keys.has(key) or not ready_to_work():
		return false
	_keys[key] = true
	_queue.append({"key": key, "pos": pos, "label": label, "run": run, "work_s": work_s, "anim": anim})
	return true


func pending() -> int:
	return _queue.size() + _workers.size()


func _process(delta: float) -> void:
	while not _queue.is_empty() and _workers.size() < MAX_WORKERS:
		_start(_queue.pop_front())
	for w in _workers.duplicate():
		if w.step(delta):
			_workers.erase(w)
			_keys.erase(w.job["key"])
			w.queue_free()


func _start(job: Dictionary) -> void:
	var w := Worker.new()
	w.anims = _anims
	w.job = job
	w.log_path = log_path
	var ang := randf() * TAU
	# Ooze up beside the chore, a little below it, so the walk reads.
	w.position = job["pos"] + Vector2(cos(ang), absf(sin(ang)) * 0.5 + 0.2) * SPAWN_DIST
	add_child(w)
	_workers.append(w)
	w._log("start %s at %d,%d" % [job["key"], int(job["pos"].x), int(job["pos"].y)])


class Worker extends Node2D:
	var anims := {}
	var job := {}
	var log_path := ""
	var _sprite: Sprite2D
	var _shadow: Sprite2D
	var _bubble: Label
	var _state := "grow"      # grow -> walk -> work -> melt
	var _t := 0.0             # time in this state
	var _ft := 0.0            # animation clock
	var _anim := "walk"
	var _did := ""

	func _ready() -> void:
		_shadow = ShadowUtil.make(HEIGHT * 0.5, 0.35, 0.3)
		_shadow.position = Vector2(0, 4)
		add_child(_shadow)
		_sprite = Sprite2D.new()
		_sprite.centered = true
		_sprite.texture_filter = CanvasItem.TEXTURE_FILTER_LINEAR_WITH_MIPMAPS
		add_child(_sprite)
		_bubble = Label.new()
		_bubble.text = str(job.get("label", ""))
		_bubble.add_theme_font_size_override("font_size", 22)
		_bubble.add_theme_color_override("font_color", Color(0.95, 0.93, 0.85))
		_bubble.add_theme_color_override("font_outline_color", Color(0.10, 0.09, 0.08))
		_bubble.add_theme_constant_override("outline_size", 6)
		_bubble.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
		_bubble.size = Vector2(420, 30)
		_bubble.position = Vector2(-210, -HEIGHT - 40)
		_bubble.modulate.a = 0.0
		add_child(_bubble)
		_set_anim("walk")
		scale = Vector2(0.01, 0.01)

	func _set_anim(a: String) -> void:
		if anims.has(a):
			_anim = a
			_ft = 0.0

	func _frame() -> void:
		var A: Dictionary = anims[_anim]
		var fs: Array = A["frames"]
		var i := int(_ft * float(A["fps"])) % fs.size()
		_sprite.texture = fs[i]
		var tex_h := float(fs[i].region.size.y)
		var s := HEIGHT / tex_h
		_sprite.scale = Vector2(s, s)
		_sprite.position = Vector2(0, -HEIGHT * 0.5)

	# One tick. True once the worker is done and can be freed.
	func step(delta: float) -> bool:
		_t += delta
		_ft += delta
		var target: Vector2 = job["pos"]
		match _state:
			"grow":
				var k := clampf(_t / GROW_S, 0.0, 1.0)
				scale = Vector2(1, 1) * (k * k * (3.0 - 2.0 * k))
				_bubble.modulate.a = k
				if k >= 1.0:
					_go("walk")
			"walk":
				var d := target - position
				if d.length() < 8.0:
					_go("work")
					_set_anim(str(job.get("anim", "tentacles")))
				else:
					position += d.limit_length(SPEED * delta)
					_sprite.flip_h = d.x < 0.0
			"work":
				if _t >= float(job.get("work_s", 1.2)):
					_go("melt")   # first: a job that errors must not run again every frame
					_set_anim("flap")
					_did = _run()
					if _did != "":
						_bubble.text = _did
			"melt":
				var k := clampf((_t - 0.6) / GROW_S, 0.0, 1.0)   # a beat to show what it did
				scale = Vector2(1, 1) * (1.0 - k * k)
				modulate.a = 1.0 - k
				if k >= 1.0:
					return true
		_frame()
		return false

	func _go(s: String) -> void:
		_state = s
		_t = 0.0

	func _run() -> String:
		var cb: Callable = job.get("run", Callable())
		var out := ""
		if cb.is_valid():
			var r = cb.call()
			out = str(r) if r != null else ""
		_log("%s %s%s" % [job.get("key", ""), job.get("label", ""), (" -> " + out) if out != "" else ""])
		return out

	func _log(line: String) -> void:
		var f := FileAccess.open(log_path, FileAccess.READ_WRITE) if FileAccess.file_exists(log_path) else FileAccess.open(log_path, FileAccess.WRITE)
		if f == null:
			return
		f.seek_end()
		f.store_line("%s %s" % [Time.get_datetime_string_from_system(), line])
		f.close()
