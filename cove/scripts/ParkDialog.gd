# Park a project in Tend. Pick the termlings that make up the project, confirm
# the ready-to-resume note their agents draft, then cove_park.py archives them,
# records a Tend someday task tagged "parked" and closes them. The same panel
# lists parked projects to bring back (Cmd+F "unpark"), and a minute poll picks
# up the ones Tend's Parked view asked to unpark.
extends CanvasLayer

const C_BG := Color(0.105, 0.113, 0.129, 0.98)
const C_FIELD := Color(0.153, 0.164, 0.188)
const C_TEXT := Color(0.925, 0.932, 0.948)
const C_MUTED := Color(0.600, 0.632, 0.690)
const C_ACCENT := Color(0.490, 0.700, 0.960)
const C_WARN := Color(0.950, 0.470, 0.470)
const POLL_MS := 60000
const DONE_MS := 2600

var directory := "/tmp/cove"
var board: Node = null
var _root: Control
var _panel: PanelContainer
var _title: Label
var _body: VBoxContainer
var _hint: Label
var _stage := ""            # loading, pick, drafting, confirm, parking, done, error, list, unparking
var _pid := -1
var _out := ""
var _anchor := ""
var _cands: Array = []
var _rows := {}             # session -> CheckBox
var _filter: LineEdit
var _count: Label
var _pick_scroll: ScrollContainer
var _draft_btn: Button
var _park_btn: Button
var _draft := {}
var _title_edit: LineEdit
var _next_edit: LineEdit
var _note_edit: TextEdit
var _parked: Array = []
var _list_query := ""
var _sel := 0
var _done_ms := 0
var _poll_pid := -1
var _next_poll_ms := 0
# Drafting, parking and unparking run behind a chip in the corner, so the board
# stays usable; the chip says what's happening and a click opens the panel.
var _chip: Button
var _chip_until := 0       # a result chip hides itself at this tick (0: stays)
var _bg := false           # the panel is hidden while its work runs
var _draft_chip_text := ""
const RESULT_MS := 7000


func _ready() -> void:
	layer = 6   # over the review dock and board chrome, like search
	_root = Control.new()
	_root.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	_root.mouse_filter = Control.MOUSE_FILTER_IGNORE
	add_child(_root)
	var center := CenterContainer.new()
	center.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	center.mouse_filter = Control.MOUSE_FILTER_IGNORE
	_root.add_child(center)
	_panel = PanelContainer.new()
	_panel.add_theme_stylebox_override("panel", _box(C_BG, 12, 20, 16))
	_panel.custom_minimum_size = Vector2(640, 0)
	_panel.visible = false
	center.add_child(_panel)
	var vb := VBoxContainer.new()
	vb.add_theme_constant_override("separation", 10)
	_panel.add_child(vb)
	_title = _label("", 17, C_TEXT)
	vb.add_child(_title)
	_body = VBoxContainer.new()
	_body.add_theme_constant_override("separation", 8)
	vb.add_child(_body)
	_hint = _label("", 12, C_MUTED)
	_hint.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_hint.custom_minimum_size.x = 600
	vb.add_child(_hint)
	_chip = Button.new()
	_chip.visible = false
	_chip.focus_mode = Control.FOCUS_NONE
	_chip.add_theme_font_size_override("font_size", 13)
	_chip.add_theme_stylebox_override("normal", _box(C_BG, 10, 14, 8))
	_chip.add_theme_stylebox_override("hover", _box(C_FIELD, 10, 14, 8))
	_chip.add_theme_stylebox_override("pressed", _box(C_FIELD, 10, 14, 8))
	_chip.anchor_left = 1.0
	_chip.anchor_right = 1.0
	_chip.anchor_top = 1.0
	_chip.anchor_bottom = 1.0
	_chip.grow_horizontal = Control.GROW_DIRECTION_BEGIN
	_chip.grow_vertical = Control.GROW_DIRECTION_BEGIN
	_chip.offset_right = -18
	_chip.offset_bottom = -18
	_chip.pressed.connect(_reveal)
	_root.add_child(_chip)


func ui_root() -> Control:
	return _root


func is_open() -> bool:
	return _panel != null and _panel.visible


# While open the panel is modal: Cove leaves every key and pointer event alone.
func owns_event(event: InputEvent) -> bool:
	if is_open():
		return event is InputEventKey or event is InputEventMouse or event is InputEventGesture
	# hidden: only a click on the chip is ours
	return _chip != null and _chip.visible and event is InputEventMouse \
		and _chip.get_global_rect().has_point(event.position)


func busy() -> bool:
	return _pid > 0 and OS.is_process_running(_pid)


# --- background chip -------------------------------------------------------------

func _set_chip(text: String, color: Color, for_ms := 0) -> void:
	_chip.text = text
	_chip.add_theme_color_override("font_color", color)
	_chip.add_theme_color_override("font_hover_color", color)
	_chip.reset_size()
	_chip.visible = true
	_chip_until = Time.get_ticks_msec() + for_ms if for_ms > 0 else 0


# Hide the panel and let the work go on; the chip shows progress.
func _to_background(text: String) -> void:
	_bg = true
	_panel.visible = false
	_set_chip(text + "  · click to look", C_MUTED)


func _reveal() -> void:
	_chip.visible = false
	_chip_until = 0
	if _stage == "":
		return
	_bg = false
	_panel.visible = true
	if _stage == "confirm" and is_instance_valid(_title_edit):
		_title_edit.grab_focus()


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


func _label(text: String, size: int, color: Color) -> Label:
	var l := Label.new()
	l.text = text
	l.add_theme_font_size_override("font_size", size)
	l.add_theme_color_override("font_color", color)
	return l


func _field_style(c: Control) -> void:
	c.add_theme_stylebox_override("normal", _box(C_FIELD, 6, 8, 6))
	c.add_theme_stylebox_override("focus", _box(C_FIELD.lightened(0.08), 6, 8, 6))
	c.add_theme_color_override("font_color", C_TEXT)
	c.add_theme_font_size_override("font_size", 14)


func _button(text: String, primary: bool, cb: Callable) -> Button:
	var b := Button.new()
	b.text = text
	b.focus_mode = Control.FOCUS_NONE
	b.add_theme_font_size_override("font_size", 14)
	var bg := C_ACCENT.darkened(0.35) if primary else C_FIELD
	b.add_theme_stylebox_override("normal", _box(bg, 6, 12, 6))
	b.add_theme_stylebox_override("hover", _box(bg.lightened(0.12), 6, 12, 6))
	b.add_theme_stylebox_override("pressed", _box(bg.darkened(0.1), 6, 12, 6))
	b.add_theme_color_override("font_color", C_TEXT)
	b.pressed.connect(cb)
	return b


func _buttons(items: Array) -> void:
	var hb := HBoxContainer.new()
	hb.alignment = BoxContainer.ALIGNMENT_END
	hb.add_theme_constant_override("separation", 8)
	for b in items:
		hb.add_child(b)
	_body.add_child(hb)


func _clear() -> void:
	for ch in _body.get_children():
		_body.remove_child(ch)
		ch.queue_free()
	_rows.clear()
	_hint.text = ""


func _show(title: String) -> void:
	_title.text = title
	_panel.visible = true


func close() -> void:
	# Read-only workers and a draft can stop; a park mid-way finishes on its own.
	# (A cancelled draft may leave its note request typed into an agent.)
	if _pid > 0 and OS.is_process_running(_pid) and _stage in ["loading", "list", "drafting"]:
		OS.kill(_pid)
	_pid = -1
	_stage = ""
	_bg = false
	_panel.visible = false
	if _chip_until == 0:
		_chip.visible = false   # a progress chip goes; a result chip stays its time
	_clear()


# --- worker ----------------------------------------------------------------------

func _start(args: Array, out: String) -> bool:
	_out = out
	if FileAccess.file_exists(out):
		DirAccess.remove_absolute(out)
	_pid = _worker(args, out)
	if _pid <= 0:
		_fail("Could not start cove_park.py.")
		return false
	return true


func _worker(args: Array, out: String) -> int:
	# The system python, like the review dock: a GUI PATH may lack a usable one.
	return OS.create_process("/usr/bin/env", ["KITTY_COVE_DIR=" + directory, "COVE_PARK_OUT=" + out,
		"COVE_PARK_LOG=" + directory + "/park-worker.log", "/bin/sh", "-c",
		'exec "$@" >/dev/null 2>>"$COVE_PARK_LOG"', "cove-park", "/usr/bin/python3",
		ProjectSettings.globalize_path("res://mcp/cove_park.py")] + args)


func _tmp(kind: String) -> String:
	return "%s/park-%s-%d.json" % [directory, kind, Time.get_ticks_usec()]


func _read(path: String) -> Dictionary:
	var f := FileAccess.open(path, FileAccess.READ)
	if f == null:
		return {}
	var d = JSON.parse_string(f.get_as_text())
	return d if d is Dictionary else {}


func _process(_delta: float) -> void:
	var now := Time.get_ticks_msec()
	if now >= _next_poll_ms:
		_next_poll_ms = now + POLL_MS
		if _poll_pid <= 0 or not OS.is_process_running(_poll_pid):
			_poll_pid = _worker(["poll"], directory + "/park-poll.json")
	if _stage == "done" and now >= _done_ms:
		close()
	if _chip_until > 0 and now >= _chip_until:
		_chip.visible = false
		_chip_until = 0
	if _pid <= 0 or OS.is_process_running(_pid):
		return
	_pid = -1
	var was_bg := _bg
	_on_result(_read(_out))
	if was_bg:
		_settle_background()


# Work that ran hidden finished: say so on the chip, keep the panel hidden.
func _settle_background() -> void:
	match _stage:
		"confirm":
			_panel.visible = false
			_set_chip("📦 resume note for “%s” is ready · click to review and park" % _draft.get("title", ""), C_ACCENT)
		"done":
			var msg := ""
			if _body.get_child_count() > 0 and _body.get_child(0) is Label:
				msg = (_body.get_child(0) as Label).text
			close()
			_set_chip("✓ " + msg, C_TEXT, RESULT_MS)
		"error":
			_panel.visible = false
			_set_chip("⚠ park failed · click for details", C_WARN)


func _on_result(res: Dictionary) -> void:
	if res.is_empty() or res.get("ok", true) == false:
		_fail(str(res.get("error", "cove_park.py exited without a result (see %s/park-worker.log)" % directory)))
		return
	match _stage:
		"loading":
			_show_pick(res)
		"drafting":
			_show_confirm(res)
		"parking":
			var closed: Dictionary = res.get("closed", {})
			var n := 0
			var stuck := []
			for sess in closed:
				if closed[sess]:
					n += 1
				else:
					stuck.append(sess)
			var msg := "Parked “%s” in Tend and closed %d termling%s." % [res.get("title", ""), n, "" if n == 1 else "s"]
			if stuck.is_empty():
				_finish(msg)
			else:
				_fail(msg + " Still running, close by hand: " + ", ".join(stuck))
		"list":
			_parked = res.get("parked", [])
			_render_list()
		"unparking":
			var back := 0
			for r in res.get("termlings", []):
				if r.has("pane"):
					back += 1
			_finish("Unparked “%s”: %d termling%s back." % [res.get("title", ""), back, "" if back == 1 else "s"])


func _fail(msg: String) -> void:
	_stage = "error"
	_clear()
	var l := _label(msg, 14, C_WARN)
	l.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	l.custom_minimum_size.x = 600
	_body.add_child(l)
	_buttons([_button("Close", true, close)])
	_panel.visible = true


func _finish(msg: String) -> void:
	_stage = "done"
	_panel.visible = true
	_clear()
	_body.add_child(_label(msg, 14, C_TEXT))
	_done_ms = Time.get_ticks_msec() + DONE_MS


# --- park: pick termlings ----------------------------------------------------------

func open_park(session: String, with_sessions: Array = []) -> void:
	if session == "":
		return
	if _bg and _stage in ["drafting", "confirm", "parking", "unparking"]:
		_reveal()   # one at a time: finish (or stop) the one in hand first
		return
	_anchor = session
	_clear()
	_show("Park a project in Tend")
	_body.add_child(_label("Finding related termlings…", 14, C_MUTED))
	_stage = "loading"
	_start(["candidates", session] + with_sessions, _tmp("cands"))


func _show_pick(res: Dictionary) -> void:
	_stage = "pick"
	_clear()
	_cands = res.get("termlings", [])
	_filter = LineEdit.new()
	_filter.placeholder_text = "filter termlings"
	_field_style(_filter)
	_filter.text_changed.connect(func(_t): _refilter())
	_filter.text_submitted.connect(func(_t): _draft_selected())
	_body.add_child(_filter)
	var scroll := ScrollContainer.new()
	scroll.custom_minimum_size = Vector2(600, 300)
	scroll.horizontal_scroll_mode = ScrollContainer.SCROLL_MODE_DISABLED
	var list := VBoxContainer.new()
	list.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	scroll.add_child(list)
	_body.add_child(scroll)
	for c in _cands:
		var cb := CheckBox.new()
		cb.focus_mode = Control.FOCUS_NONE
		cb.button_pressed = bool(c.get("suggest", false))
		cb.add_theme_font_size_override("font_size", 13)
		var where := str(c.get("host", "")) if str(c.get("host", "")) != "" else str(c.get("cwd", "")).get_file()
		var bits := [str(c.get("name", "")), str(c.get("agent", "")), where]
		if str(c.get("why", "")) != "":
			bits.append(str(c.why))
		cb.text = "  ·  ".join(bits)
		cb.toggled.connect(func(_on): _update_count())
		cb.add_theme_color_override("font_hover_color", C_TEXT)
		cb.add_theme_color_override("font_pressed_color", C_ACCENT.lightened(0.25))
		cb.add_theme_color_override("font_hover_pressed_color", C_ACCENT.lightened(0.25))
		cb.add_theme_color_override("font_color", C_MUTED)
		list.add_child(cb)
		_rows[str(c.session)] = cb
	_count = _label("", 12, C_MUTED)
	_body.add_child(_count)
	_draft_btn = _button("Write resume note", true, _draft_selected)
	_buttons([_button("Cancel", false, close), _draft_btn])
	_hint.text = "Tick every termling that belongs to this project, local or remote. Idle agents write their own resume note; the rest get a draft from their screen and git. You confirm it next."
	_update_count()
	_filter.grab_focus()
	_pick_scroll = scroll
	_scroll_top.call_deferred()


func _scroll_top() -> void:
	await get_tree().process_frame   # after the rows are laid out
	if is_instance_valid(_pick_scroll):
		_pick_scroll.scroll_vertical = 0


func _refilter() -> void:
	var q := _filter.text.strip_edges().to_lower()
	for c in _cands:
		var cb: CheckBox = _rows[str(c.session)]
		cb.visible = cb.button_pressed or q == "" or cb.text.to_lower().contains(q)


func _selected() -> Array:
	var out := []
	for c in _cands:
		if (_rows[str(c.session)] as CheckBox).button_pressed:
			out.append(str(c.session))
	return out


func _update_count() -> void:
	var n := _selected().size()
	_count.text = "%d termling%s selected" % [n, "" if n == 1 else "s"]
	if is_instance_valid(_draft_btn):
		_draft_btn.disabled = n == 0


func _draft_selected() -> void:
	var sessions := _selected()
	if sessions.is_empty():
		_count.text = "Tick at least one termling."
		return
	_stage = "drafting"
	_clear()
	_body.add_child(_label("Asking %d termling%s for a resume note…" % [sessions.size(), "" if sessions.size() == 1 else "s"], 14, C_TEXT))
	_hint.text = "An idle agent gets up to 2½ minutes to answer; this runs in the background. Nothing is closed yet."
	_buttons([_button("Stop", false, close),
		_button("Hide", true, func(): _to_background(_draft_chip_text))])
	var base := _tmp("draft")
	if _start(["draft", base] + sessions, base + ".result.json"):
		_draft_chip_text = "📦 asking %d termling%s for a resume note…" % [sessions.size(), "" if sessions.size() == 1 else "s"]
		_to_background(_draft_chip_text)


# --- park: confirm the note ----------------------------------------------------------

func _show_confirm(res: Dictionary) -> void:
	_stage = "confirm"
	_clear()
	_draft = res
	_body.add_child(_label("Project", 12, C_MUTED))
	_title_edit = LineEdit.new()
	_title_edit.text = str(res.get("title", ""))
	_field_style(_title_edit)
	_title_edit.text_submitted.connect(func(_t): _park())
	_body.add_child(_title_edit)
	_body.add_child(_label("Next action", 12, C_MUTED))
	_next_edit = LineEdit.new()
	_next_edit.text = str(res.get("next_step", ""))
	_field_style(_next_edit)
	_next_edit.text_submitted.connect(func(_t): _park())
	_body.add_child(_next_edit)
	_body.add_child(_label("Resume note", 12, C_MUTED))
	_note_edit = TextEdit.new()
	_note_edit.text = str(res.get("note", ""))
	_note_edit.wrap_mode = TextEdit.LINE_WRAPPING_BOUNDARY
	_note_edit.custom_minimum_size = Vector2(600, 260)
	_field_style(_note_edit)
	_body.add_child(_note_edit)
	var names := []
	for t in res.get("termlings", []):
		var src: String = {"agent": "its agent", "haiku": "drafted", "blank": "no draft"}.get(str(t.get("note_source", "")), "")
		names.append("%s (%s%s)" % [t.get("name", t.get("session", "")),
			(str(t.host) + ", ") if str(t.get("host", "")) != "" else "", src])
	var closes := _label("Closes: " + ", ".join(names), 12, C_MUTED)
	closes.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	closes.custom_minimum_size.x = 600
	_body.add_child(closes)
	var n: int = res.get("termlings", []).size()
	_park_btn = _button("Park and close %d" % n, true, _park)
	_buttons([_button("Cancel", false, close), _park_btn])
	_next_edit.text_changed.connect(func(_t): _park_btn.disabled = _next_edit.text.strip_edges() == "")
	_park_btn.disabled = _next_edit.text.strip_edges() == ""
	_hint.text = "⌘↩ parks. Tend gets the note, every termling's own note and how to resume it (someday · parked, review in 2 weeks). Scrollback is archived in ~/.cove/parked."
	_title_edit.caret_column = _title_edit.text.length()
	if not _bg:   # hidden, it must not take the keyboard; _reveal focuses it
		_title_edit.grab_focus()


func _park() -> void:
	if _stage != "confirm":
		return
	if _next_edit.text.strip_edges() == "":
		_next_edit.placeholder_text = "a next action is needed: what to do first on return"
		_next_edit.grab_focus()
		return
	var req := {"title": _title_edit.text.strip_edges(), "next_step": _next_edit.text.strip_edges(),
		"note": _note_edit.text, "termlings": _draft.get("termlings", [])}
	var base := _tmp("park")
	var f := FileAccess.open(base, FileAccess.WRITE)
	if f == null:
		_fail("Could not write %s." % base)
		return
	f.store_string(JSON.stringify(req))
	f.close()
	_stage = "parking"
	_clear()
	_body.add_child(_label("Archiving, recording in Tend, closing…", 14, C_TEXT))
	_hint.text = "Esc hides this; it keeps going and shows the result when done."
	if _start(["park", base], base + ".result.json"):
		_to_background("📦 parking “%s”…" % req.title)


# --- unpark ----------------------------------------------------------------------

func open_unpark(query := "") -> void:
	if _bg and _stage in ["drafting", "confirm", "parking", "unparking"]:
		_reveal()
		return
	_list_query = query.strip_edges().to_lower()
	_sel = 0
	_clear()
	_show("Parked projects")
	_body.add_child(_label("Asking Tend…", 14, C_MUTED))
	_stage = "list"
	_start(["list"], _tmp("list"))


func _visible_parked() -> Array:
	var out := []
	for p in _parked:
		var hay := (str(p.get("title", "")) + " " + str(p.get("next_step", ""))).to_lower()
		if _list_query == "" or hay.contains(_list_query):
			out.append(p)
	return out


func _render_list() -> void:
	_stage = "list"
	_clear()
	var rows := _visible_parked()
	if rows.is_empty():
		_body.add_child(_label("Nothing parked%s." % (" matches “%s”" % _list_query if _list_query != "" else ""), 14, C_MUTED))
		_buttons([_button("Close", true, close)])
		return
	_sel = clampi(_sel, 0, rows.size() - 1)
	var today := Time.get_date_string_from_system()
	for i in rows.size():
		var p: Dictionary = rows[i]
		var review := str(p.get("review_on", ""))
		var meta := "%d termling%s · %s" % [int(p.get("termlings", 0)), "" if int(p.get("termlings", 0)) == 1 else "s",
			", ".join(p.get("hosts", []))]
		if review != "" and review != "<null>":
			meta += " · review " + review + (" (due)" if review <= today else "")
		var b := Button.new()
		b.alignment = HORIZONTAL_ALIGNMENT_LEFT
		b.focus_mode = Control.FOCUS_NONE
		b.text = ("▸ " if i == _sel else "   ") + str(p.get("title", "")) + "\n     " + str(p.get("next_step", "")).left(90) + "\n     " + meta
		b.add_theme_font_size_override("font_size", 13)
		b.add_theme_color_override("font_color", C_TEXT if i == _sel else C_MUTED)
		b.add_theme_stylebox_override("normal", _box(C_FIELD if i == _sel else Color.TRANSPARENT, 6, 8, 4))
		b.add_theme_stylebox_override("hover", _box(C_FIELD, 6, 8, 4))
		var idx := i
		b.pressed.connect(func(): _sel = idx; _unpark_selected())
		_body.add_child(b)
	_hint.text = "↑↓ choose · ↩ bring it back (same names and places, agents resumed) · Esc close"


func _unpark_selected() -> void:
	var rows := _visible_parked()
	if rows.is_empty():
		return
	var p: Dictionary = rows[_sel]
	_stage = "unparking"
	_clear()
	_body.add_child(_label("Bringing back “%s”…" % p.get("title", ""), 14, C_TEXT))
	_hint.text = "Esc hides this; it keeps going and shows the result when done."
	if _start(["unpark", str(p.task_id)], _tmp("unpark")):
		_to_background("📦 bringing back “%s”…" % p.get("title", ""))


# --- keys ------------------------------------------------------------------------

func _input(event: InputEvent) -> void:
	if not is_open() or not (event is InputEventKey and event.pressed):
		return
	var k: int = event.keycode
	var handled := true
	if k == KEY_ESCAPE:
		if _stage == "drafting":
			_to_background(_draft_chip_text)
		elif _stage in ["parking", "unparking"]:
			_to_background(_chip.text.trim_suffix("  · click to look") if _chip.text != "" else "📦 working…")
		else:
			close()
	elif _stage == "confirm" and k in [KEY_ENTER, KEY_KP_ENTER] and (event.meta_pressed or event.ctrl_pressed):
		_park()
	elif _stage == "list" and k in [KEY_UP, KEY_DOWN, KEY_K, KEY_J]:
		var n := _visible_parked().size()
		if n > 0:
			_sel = wrapi(_sel + (-1 if k in [KEY_UP, KEY_K] else 1), 0, n)
			_render_list()
	elif _stage == "list" and k in [KEY_ENTER, KEY_KP_ENTER]:
		_unpark_selected()
	elif _stage in ["done", "error"] and k in [KEY_ENTER, KEY_KP_ENTER]:
		close()
	else:
		handled = false
	if handled:
		get_viewport().set_input_as_handled()
