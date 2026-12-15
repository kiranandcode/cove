# The approval card: an agent asked (cove_mcp request_action) to act on
# termlings it did not spawn. One card per request lists the target termlings,
# the exact action and the agent's reason. The user approves the batch with one
# click, unticks single termlings, and for typing/moving may let the agent keep
# doing that to those termlings for N minutes. Only a click here (or ⌘↩ after
# clicking the card) writes a decision; no command channel can, so an agent
# cannot approve its own request. Default is deny: an unanswered request expires.
#
# The card never takes the keyboard by itself: it pops up while the user may be
# typing into a terminal, so keys stay with the terminal until the card is
# clicked. Buttons ignore clicks for a moment after a card appears.
extends CanvasLayer

const C_BG := Color(0.105, 0.113, 0.129, 0.98)
const C_FIELD := Color(0.153, 0.164, 0.188)
const C_TEXT := Color(0.925, 0.932, 0.948)
const C_MUTED := Color(0.600, 0.632, 0.690)
const C_ACCENT := Color(0.490, 0.700, 0.960)
const C_WARN := Color(0.950, 0.470, 0.470)
const C_CODE := Color(0.980, 0.820, 0.520)
const SCAN_MS := 1000
const GUARD_MS := 800
const GRANTS := [0, 10, 30, 60]

var directory := "/tmp/cove"
var board: Node = null
var mcp_path := ""            # cove_mcp.py; default res://mcp/cove_mcp.py
var spawn_executor := true    # tests turn this off
var _root: Control
var _panel: PanelContainer
var _body: VBoxContainer
var _queue: Array = []        # open requests, oldest first
var _cur := {}                # the request on the card
var _rows := {}               # session -> CheckBox
var _grant: OptionButton
var _approve_btn: Button
var _deny_btn: Button
var _count: Label
var _armed := false           # the user clicked the card: ⌘↩ / Esc are ours
var _shown_ms := 0
var _next_scan_ms := 0
var _decided := {}            # ids written this run (until the files say so)


func _ready() -> void:
	layer = 7   # over the park dialog and review dock
	_root = Control.new()
	_root.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	_root.mouse_filter = Control.MOUSE_FILTER_IGNORE
	add_child(_root)
	var top := MarginContainer.new()
	top.set_anchors_and_offsets_preset(Control.PRESET_TOP_WIDE)
	top.add_theme_constant_override("margin_top", 28)
	top.mouse_filter = Control.MOUSE_FILTER_IGNORE
	_root.add_child(top)
	var center := CenterContainer.new()
	center.mouse_filter = Control.MOUSE_FILTER_IGNORE
	top.add_child(center)
	_panel = PanelContainer.new()
	var sb := _box(C_BG, 12, 18, 14)
	sb.border_color = C_CODE.darkened(0.25)
	sb.set_border_width_all(2)
	_panel.add_theme_stylebox_override("panel", sb)
	_panel.custom_minimum_size = Vector2(600, 0)
	_panel.visible = false
	_panel.gui_input.connect(_on_panel_input)
	center.add_child(_panel)
	_body = VBoxContainer.new()
	_body.add_theme_constant_override("separation", 8)
	_panel.add_child(_body)
	if mcp_path == "":
		mcp_path = ProjectSettings.globalize_path("res://mcp/cove_mcp.py")


func ui_root() -> Control:
	return _root


func is_open() -> bool:
	return _panel != null and _panel.visible


func pending() -> int:
	return _queue.size()


# Pointer events over the card are the card's; keys only once the user clicked it.
func owns_event(event: InputEvent) -> bool:
	if not is_open():
		return false
	if event is InputEventKey:
		return _armed
	if event is InputEventMouse:
		var over := _panel.get_global_rect().has_point(event.position)
		if event is InputEventMouseButton and event.pressed and not over:
			_armed = false   # a click elsewhere hands the keyboard back
		return over
	return false


func _on_panel_input(event: InputEvent) -> void:
	if event is InputEventMouseButton and event.pressed:
		_armed = true


# --- widgets -------------------------------------------------------------------

func _box(bg: Color, radius: int, pad_x := 0, pad_y := 0) -> StyleBoxFlat:
	var sb := StyleBoxFlat.new()
	sb.bg_color = bg
	sb.set_corner_radius_all(radius)
	sb.content_margin_left = pad_x
	sb.content_margin_right = pad_x
	sb.content_margin_top = pad_y
	sb.content_margin_bottom = pad_y
	return sb


func _label(text: String, size: int, color: Color, wrap := false) -> Label:
	var l := Label.new()
	l.text = text
	l.add_theme_font_size_override("font_size", size)
	l.add_theme_color_override("font_color", color)
	if wrap:
		l.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
		l.custom_minimum_size.x = 560
	return l


func _button(text: String, primary: bool, cb: Callable) -> Button:
	var b := Button.new()
	b.text = text
	b.focus_mode = Control.FOCUS_NONE
	b.add_theme_font_size_override("font_size", 14)
	var bg := C_ACCENT.darkened(0.35) if primary else C_FIELD
	b.add_theme_stylebox_override("normal", _box(bg, 6, 12, 6))
	b.add_theme_stylebox_override("hover", _box(bg.lightened(0.12), 6, 12, 6))
	b.add_theme_stylebox_override("pressed", _box(bg.darkened(0.1), 6, 12, 6))
	b.add_theme_stylebox_override("disabled", _box(bg.darkened(0.3), 6, 12, 6))
	b.add_theme_color_override("font_color", C_TEXT)
	b.pressed.connect(cb)
	return b


# --- the queue -------------------------------------------------------------------

func _adir() -> String:
	return directory + "/approvals"


func _read(path: String) -> Dictionary:
	var f := FileAccess.open(path, FileAccess.READ)
	if f == null:
		return {}
	var d = JSON.parse_string(f.get_as_text())
	return d if d is Dictionary else {}


# Requests nobody has answered yet, oldest first.
func scan() -> void:
	var out := []
	var d := DirAccess.open(_adir())
	if d != null:
		var now := Time.get_unix_time_from_system()
		for n in d.get_files():
			if not n.ends_with(".request.json"):
				continue
			var rid := n.trim_suffix(".request.json")
			if _decided.has(rid):
				continue
			if FileAccess.file_exists("%s/%s.decision.json" % [_adir(), rid]) \
					or FileAccess.file_exists("%s/%s.result.json" % [_adir(), rid]) \
					or FileAccess.file_exists("%s/%s.cancel.json" % [_adir(), rid]):
				continue
			var req := _read(_adir() + "/" + n)
			if req.is_empty() or str(req.get("id", "")) != rid or float(req.get("expires", 0)) < now:
				continue
			out.append(req)
	out.sort_custom(func(a, b): return float(a.get("ts", 0)) < float(b.get("ts", 0)))
	_queue = out
	if _queue.is_empty():
		if is_open():
			_hide()
	elif _cur.is_empty() or not _queue.any(func(r): return r.id == _cur.id):
		_show(_queue[0])
	else:
		_update_count()


func _process(_delta: float) -> void:
	var now := Time.get_ticks_msec()
	if now >= _next_scan_ms:
		_next_scan_ms = now + SCAN_MS
		scan()
	if is_open() and is_instance_valid(_approve_btn):
		var guarded := now - _shown_ms < GUARD_MS
		_deny_btn.disabled = guarded
		_approve_btn.disabled = guarded or _selected().is_empty()


# Called for the control channel's "approval_open": look now, not in a second.
func poke() -> void:
	_next_scan_ms = 0


func _hide() -> void:
	_panel.visible = false
	_cur = {}
	_armed = false
	for ch in _body.get_children():
		_body.remove_child(ch)
		ch.queue_free()
	_rows.clear()


# --- the card ----------------------------------------------------------------------

func _who(t: Dictionary) -> String:
	var name := str(t.get("name", ""))
	if name == "":
		name = ("termling #%d" % int(t.id)) if t.get("id") != null else str(t.get("session", "?"))
	return name


func _show(req: Dictionary) -> void:
	_hide()
	_cur = req
	_shown_ms = Time.get_ticks_msec()
	var asker: Dictionary = req.get("requester", {})
	var needs: Array = req.get("needs", [])
	var n := needs.size()
	var head := "%s%s asks to act on %d termling%s it didn't spawn" % [
		_who(asker), (" (%s)" % asker.agent) if str(asker.get("agent", "")) != "" else "",
		n, "" if n == 1 else "s"]
	_body.add_child(_label(head, 16, C_TEXT, true))
	var act := _label(str(req.get("summary", "")), 15, C_WARN if str(req.get("action", {}).get("kind", "")) == "kill" else C_CODE, true)
	_body.add_child(act)
	_body.add_child(_label("Why: " + str(req.get("reason", "")), 13, C_MUTED, true))
	var scroll := ScrollContainer.new()
	scroll.custom_minimum_size = Vector2(560, mini(n, 8) * 26 + 6)
	scroll.horizontal_scroll_mode = ScrollContainer.SCROLL_MODE_DISABLED
	var list := VBoxContainer.new()
	list.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	scroll.add_child(list)
	_body.add_child(scroll)
	for t in needs:
		var cb := CheckBox.new()
		cb.focus_mode = Control.FOCUS_NONE
		cb.button_pressed = true
		cb.add_theme_font_size_override("font_size", 13)
		var where := str(t.get("host", "")) if str(t.get("host", "")) != "" else str(t.get("cwd", "")).get_file()
		var bits := [_who(t)]
		for b in [str(t.get("agent", "")), where]:
			if b != "" and b != bits[0]:
				bits.append(b)
		if t.get("id") != null:
			bits.append("#%d" % int(t.id))
		cb.text = "  ·  ".join(bits)
		cb.add_theme_color_override("font_color", C_MUTED)
		cb.add_theme_color_override("font_pressed_color", C_TEXT)
		cb.add_theme_color_override("font_hover_pressed_color", C_TEXT)
		cb.toggled.connect(func(_on): _update_count())
		list.add_child(cb)
		_rows[str(t.session)] = cb
	var pre: Array = req.get("allowed", [])
	if not pre.is_empty():
		_body.add_child(_label("Also runs on %d it may already drive (its own children or an earlier grant)." % pre.size(), 12, C_MUTED, true))
	var hb := HBoxContainer.new()
	hb.add_theme_constant_override("separation", 8)
	_count = _label("", 12, C_MUTED)
	_count.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	hb.add_child(_count)
	_grant = OptionButton.new()
	_grant.focus_mode = Control.FOCUS_NONE
	_grant.add_theme_font_size_override("font_size", 13)
	for m in GRANTS:
		_grant.add_item("Just this once" if m == 0 else "Let it repeat for %d min" % m, m)
	_grant.visible = str(req.get("action", {}).get("kind", "")) != "kill"   # every close is asked
	hb.add_child(_grant)
	_deny_btn = _button("Deny", false, func(): decide(false))
	_approve_btn = _button("Approve", true, func(): decide(true))
	hb.add_child(_deny_btn)
	hb.add_child(_approve_btn)
	_body.add_child(hb)
	_body.add_child(_label("Nothing runs until you choose; unanswered, it expires. Click the card, then ⌘↩ approves · Esc denies.", 11, C_MUTED, true))
	_panel.visible = true
	_update_count()


func _selected() -> Array:
	var out := []
	for s in _rows:
		if (_rows[s] as CheckBox).button_pressed:
			out.append(s)
	return out


func _update_count() -> void:
	if not is_instance_valid(_count):
		return
	var k := _selected().size()
	var more := _queue.size() - 1
	_count.text = "%d of %d ticked%s" % [k, _rows.size(), ("  ·  %d more waiting" % more) if more > 0 else ""]
	if is_instance_valid(_approve_btn):
		_approve_btn.text = "Approve %d" % k


# The user's decision. Writes <id>.decision.json, then runs the executor.
func decide(approve: bool, grant_minutes := -1) -> bool:
	if _cur.is_empty() or Time.get_ticks_msec() - _shown_ms < GUARD_MS:
		return false
	var sessions := _selected() if approve else []
	if approve and sessions.is_empty():
		return false
	var minutes := 0
	if approve and _grant.visible:
		minutes = grant_minutes if grant_minutes >= 0 else _grant.get_selected_id()
	var rid := str(_cur.id)
	var user := OS.get_environment("USER")
	var dec := {"id": rid, "decision": "approve" if approve else "deny",
		"sessions": sessions, "grant_minutes": minutes,
		"ts": Time.get_unix_time_from_system(),
		"by": "%s (the user, in the Cove)" % (user if user != "" else "user"),
		"via": "Cove approval card"}
	var path := "%s/%s.decision.json" % [_adir(), rid]
	var tmp := path + ".tmp"
	var f := FileAccess.open(tmp, FileAccess.WRITE)
	if f == null:
		push_warning("approval: could not write " + tmp)
		return false
	f.store_string(JSON.stringify(dec))
	f.close()
	DirAccess.rename_absolute(tmp, path)
	_decided[rid] = true
	if spawn_executor:
		OS.create_process("/usr/bin/env", ["KITTY_COVE_DIR=" + directory, "/bin/sh", "-c",
			'exec "$@" >/dev/null 2>>"$KITTY_COVE_DIR/approval-worker.log"', "cove-approve",
			"/usr/bin/python3", mcp_path, "--execute-approval", rid])
	_hide()
	scan()
	return true


func untick(session: String) -> void:
	if _rows.has(session):
		(_rows[session] as CheckBox).button_pressed = false
		_update_count()


func current_id() -> String:
	return str(_cur.get("id", ""))


func _input(event: InputEvent) -> void:
	if not is_open() or not _armed or not (event is InputEventKey and event.pressed):
		return
	var k: int = event.keycode
	if k == KEY_ESCAPE:
		decide(false)
	elif k in [KEY_ENTER, KEY_KP_ENTER] and (event.meta_pressed or event.ctrl_pressed):
		decide(true)
	else:
		return
	get_viewport().set_input_as_handled()
