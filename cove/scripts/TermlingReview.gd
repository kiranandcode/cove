# Docked review panel. Python owns inventory, classification, archive and close.
# Only explicit mouse/keyboard actions here create user approvals. Moving the
# selection between cards flies the board camera to that termling but never
# approves anything and never focuses (or types into) its terminal.
extends CanvasLayer

const WIDTH_MIN := 320.0
const WIDTH_MAX_FRACTION := 0.7
const WIDTH_DEFAULT := 420.0
const MARGIN := 10.0
const VERDICT_ORDER := ["close", "check", "keep"]
const FILTERS := {"check": ["close", "check"], "keep": ["keep"], "all": ["close", "check", "keep"]}

# Calm slate palette: one accent, one colour per proposal.
const C_BG := Color(0.105, 0.113, 0.129, 0.97)
const C_CARD := Color(0.153, 0.164, 0.188)
const C_CARD_HOVER := Color(0.180, 0.192, 0.220)
const C_LINE := Color(1, 1, 1, 0.07)
const C_TEXT := Color(0.925, 0.932, 0.948)
const C_MUTED := Color(0.600, 0.632, 0.690)
const C_ACCENT := Color(0.490, 0.700, 0.960)
const C_KEEP := Color(0.400, 0.760, 0.560)
const C_CHECK := Color(0.940, 0.740, 0.380)
const C_CLOSE := Color(0.950, 0.470, 0.470)

var directory := "/tmp/cove"
var poll_resources := true
var settings_path := "user://termling_review.cfg"   # dock width and tab
var board: Node = null
var _theme: Theme
var _root: Control          # full-window holder for the dock and the edge tab
var _dock: PanelContainer
var _edge: Control          # drag handle on the dock's inner edge
var _tab: Button            # slim handle on the window edge while the dock is hidden
var _title: Label
var _counts_label: Label
var _close_x: Button
var _tabs := {}
var _filter := "check"
var _clear_btn: Button      # "Select clear cases": group approval of deterministic closes only
var _unselect_btn: Button
var _feedback: Label
var _scroll: ScrollContainer
var _rows: VBoxContainer
var _empty: Label
var _selected_label: Label
var _hint: Label
var _apply_button: Button
var _width := WIDTH_DEFAULT
var _dragging_edge := false
var _board_button := MOUSE_BUTTON_NONE   # a press began on the board: it gets the whole drag, even over the dock
var _refresh_from_id := ""  # review_id when the running refresh started
var _ui_scale := 0.0
var _active := false        # the dock has the keyboard (opened by ⇧⌘R, or clicked)
var _confirming := false    # Enter/"Close N" pressed once; a second press applies
var _report := {}
var _report_mtime := 0
var _next_report_check_ms := 0
var _facts: Array = []
var _widgets: Array = []
var _accepted := {}
var _scopes := {}
var _selected := -1
var _next_probe_ms := 0
var _probe_started_ms := 0
var _thumb_elapsed := 0.0
var _probe_pid := -1
var _apply_pid := -1
var _result_path := ""
var _applying := false
var _warning := false
var _refresh_pid := -1
var _apply_summary := ""    # kept on screen across the refresh that follows an apply
var _refresh_button: Button
var _age_label: Label
var _age_tick_ms := 0
const STALE_SECONDS := 600   # older than this, warn that closes will likely be refused
const REFRESH_ON_OPEN_SECONDS := 120   # opening a review older than this takes a fresh one


func _ready() -> void:
	layer = 4   # over the board chrome (also 4, built earlier); under rename (5) and search/radial (6)
	_theme = _build_theme()
	_load_settings()
	_root = Control.new()
	_root.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	_root.mouse_filter = Control.MOUSE_FILTER_IGNORE
	_root.theme = _theme
	add_child(_root)
	_build_tab()
	_build_dock()
	_refresh_resources()
	get_viewport().size_changed.connect(_apply_width)


# --- theme --------------------------------------------------------------------

func _box(bg: Color, radius: int, pad_x := 0, pad_y := 0, border := Color.TRANSPARENT, border_w := 0) -> StyleBoxFlat:
	var sb := StyleBoxFlat.new()
	sb.bg_color = bg
	sb.set_corner_radius_all(radius)
	sb.corner_detail = 6
	sb.anti_aliasing = true
	sb.content_margin_left = pad_x
	sb.content_margin_right = pad_x
	sb.content_margin_top = pad_y
	sb.content_margin_bottom = pad_y
	if border_w > 0:
		sb.border_color = border
		sb.set_border_width_all(border_w)
	return sb


func _variation(theme: Theme, name: String, base: String) -> void:
	theme.set_type_variation(name, base)


func _button_styles(theme: Theme, type: String, normal: StyleBox, hover: StyleBox, pressed: StyleBox, disabled: StyleBox) -> void:
	theme.set_stylebox("normal", type, normal)
	theme.set_stylebox("hover", type, hover)
	theme.set_stylebox("pressed", type, pressed)
	theme.set_stylebox("hover_pressed", type, pressed)
	theme.set_stylebox("disabled", type, disabled)
	theme.set_stylebox("focus", type, StyleBoxEmpty.new())


func _label_type(theme: Theme, name: String, color: Color, size: int) -> void:
	_variation(theme, name, "Label")
	theme.set_color("font_color", name, color)
	theme.set_font_size("font_size", name, size)


func _build_theme() -> Theme:
	var t := Theme.new()
	t.default_font_size = 14
	t.set_color("font_color", "Label", C_TEXT)
	t.set_color("font_color", "Button", C_TEXT)
	t.set_color("font_hover_color", "Button", C_TEXT)
	t.set_color("font_pressed_color", "Button", C_TEXT)
	t.set_color("font_hover_pressed_color", "Button", C_TEXT)
	t.set_color("font_disabled_color", "Button", Color(C_MUTED, 0.5))
	t.set_color("font_focus_color", "Button", C_TEXT)
	_button_styles(t, "Button", _box(C_CARD, 10, 12, 6), _box(C_CARD_HOVER, 10, 12, 6),
		_box(C_CARD_HOVER, 10, 12, 6), _box(Color(C_CARD, 0.5), 10, 12, 6))
	t.set_stylebox("panel", "TooltipPanel", _box(Color(0.07, 0.075, 0.085, 0.98), 8, 10, 6))
	t.set_color("font_color", "TooltipLabel", C_TEXT)
	# The dock itself, and its sticky footer.
	_variation(t, "ReviewDock", "PanelContainer")
	t.set_stylebox("panel", "ReviewDock", _box(C_BG, 16, 0, 0, C_LINE, 1))
	_variation(t, "ReviewFooter", "PanelContainer")
	var footer := _box(Color(0.125, 0.134, 0.153), 0, 16, 12)
	footer.corner_radius_bottom_left = 16
	footer.corner_radius_bottom_right = 16
	footer.border_color = C_LINE
	footer.border_width_top = 1
	t.set_stylebox("panel", "ReviewFooter", footer)
	# Cards.
	_variation(t, "ReviewCard", "PanelContainer")
	t.set_stylebox("panel", "ReviewCard", _box(C_CARD, 12, 10, 10, C_CARD, 2))
	_variation(t, "ReviewCardSelected", "PanelContainer")
	t.set_stylebox("panel", "ReviewCardSelected", _box(C_CARD_HOVER, 12, 10, 10, C_ACCENT, 2))
	_variation(t, "ReviewThumb", "Panel")
	t.set_stylebox("panel", "ReviewThumb", _box(Color(0.06, 0.065, 0.075), 8))
	# Proposal pills.
	for kind in [["Keep", C_KEEP], ["Check", C_CHECK], ["Close", C_CLOSE]]:
		_variation(t, "ReviewPill" + kind[0], "PanelContainer")
		t.set_stylebox("panel", "ReviewPill" + kind[0], _box(Color(kind[1], 0.16), 9, 8, 1))
		_label_type(t, "ReviewPillText" + kind[0], kind[1], 11)
	# Text.
	_label_type(t, "ReviewTitle", C_TEXT, 16)
	_label_type(t, "ReviewName", C_TEXT, 14)
	_label_type(t, "ReviewMuted", C_MUTED, 12)
	_label_type(t, "ReviewWarn", C_CHECK, 12)
	# Filter tabs: a segmented control of rounded pills.
	_variation(t, "ReviewTabs", "PanelContainer")
	t.set_stylebox("panel", "ReviewTabs", _box(Color(0.075, 0.081, 0.094), 12, 3, 3))
	_variation(t, "ReviewTab", "Button")
	_button_styles(t, "ReviewTab", _box(Color.TRANSPARENT, 9, 10, 5), _box(Color(1, 1, 1, 0.05), 9, 10, 5),
		_box(C_CARD_HOVER, 9, 10, 5), _box(Color.TRANSPARENT, 9, 10, 5))
	t.set_color("font_color", "ReviewTab", C_MUTED)
	t.set_color("font_hover_color", "ReviewTab", C_TEXT)
	t.set_font_size("font_size", "ReviewTab", 13)
	# Quiet text buttons, the primary (destructive) action, and the round select toggle.
	_variation(t, "ReviewGhost", "Button")
	_button_styles(t, "ReviewGhost", _box(Color.TRANSPARENT, 9, 8, 4), _box(Color(1, 1, 1, 0.06), 9, 8, 4),
		_box(Color(1, 1, 1, 0.1), 9, 8, 4), _box(Color.TRANSPARENT, 9, 8, 4))
	t.set_color("font_color", "ReviewGhost", C_MUTED)
	t.set_font_size("font_size", "ReviewGhost", 13)
	_variation(t, "ReviewPrimary", "Button")
	_button_styles(t, "ReviewPrimary", _box(Color(C_CLOSE, 0.85), 11, 14, 7), _box(C_CLOSE, 11, 14, 7),
		_box(C_CLOSE.darkened(0.15), 11, 14, 7), _box(Color(1, 1, 1, 0.06), 11, 14, 7))
	t.set_color("font_color", "ReviewPrimary", Color(0.1, 0.06, 0.06))
	t.set_color("font_hover_color", "ReviewPrimary", Color(0.1, 0.06, 0.06))
	t.set_color("font_pressed_color", "ReviewPrimary", Color(0.1, 0.06, 0.06))
	_variation(t, "ReviewToggle", "Button")
	_button_styles(t, "ReviewToggle", _box(Color.TRANSPARENT, 12, 0, 0, Color(C_MUTED, 0.7), 2),
		_box(Color(1, 1, 1, 0.06), 12, 0, 0, C_TEXT, 2), _box(C_CLOSE, 12, 0, 0, C_CLOSE, 2),
		_box(Color.TRANSPARENT, 12, 0, 0, Color(C_MUTED, 0.2), 2))
	t.set_color("font_pressed_color", "ReviewToggle", Color(0.1, 0.06, 0.06))
	t.set_color("font_hover_pressed_color", "ReviewToggle", Color(0.1, 0.06, 0.06))
	t.set_font_size("font_size", "ReviewToggle", 13)
	_variation(t, "ReviewEdgeTab", "Button")
	_button_styles(t, "ReviewEdgeTab", _box(Color(C_BG, 0.75), 10, 4, 10, C_LINE, 1),
		_box(C_BG, 10, 4, 10, Color(C_ACCENT, 0.5), 1), _box(C_BG, 10, 4, 10, C_ACCENT, 1), _box(C_BG, 10, 4, 10))
	t.set_color("font_color", "ReviewEdgeTab", C_MUTED)
	t.set_font_size("font_size", "ReviewEdgeTab", 12)
	t.set_stylebox("panel", "ScrollContainer", StyleBoxEmpty.new())
	t.set_stylebox("scroll", "VScrollBar", _box(Color.TRANSPARENT, 4, 4, 0))
	t.set_stylebox("grabber", "VScrollBar", _box(Color(1, 1, 1, 0.12), 4, 4, 0))
	t.set_stylebox("grabber_highlight", "VScrollBar", _box(Color(1, 1, 1, 0.22), 4, 4, 0))
	t.set_stylebox("grabber_pressed", "VScrollBar", _box(Color(1, 1, 1, 0.3), 4, 4, 0))
	return t


# --- layout -------------------------------------------------------------------

func _no_focus(control: Control) -> Control:
	control.focus_mode = Control.FOCUS_NONE   # keys are routed by _input, never to a widget
	return control


func _text(text: String, type: String, parent: Node, expand := true) -> Label:
	var label := Label.new()
	label.text = text
	label.theme_type_variation = type
	label.clip_text = true
	label.text_overrun_behavior = TextServer.OVERRUN_TRIM_ELLIPSIS
	if expand:
		label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	parent.add_child(label)
	return label


func _button(text: String, type: String, parent: Node, callback: Callable) -> Button:
	var button: Button = _no_focus(Button.new())
	button.text = text
	button.theme_type_variation = type
	button.pressed.connect(callback)
	parent.add_child(button)
	return button


func _margin(parent: Node, x: int, top: int, bottom: int) -> VBoxContainer:
	var margin := MarginContainer.new()
	margin.add_theme_constant_override("margin_left", x)
	margin.add_theme_constant_override("margin_right", x)
	margin.add_theme_constant_override("margin_top", top)
	margin.add_theme_constant_override("margin_bottom", bottom)
	parent.add_child(margin)
	var box := VBoxContainer.new()
	box.add_theme_constant_override("separation", 10)
	margin.add_child(box)
	return box


func _build_tab() -> void:
	_tab = _button("‹", "ReviewEdgeTab", _root, func(): show_review())
	_tab.anchor_left = 1.0
	_tab.anchor_right = 1.0
	_tab.anchor_top = 0.5
	_tab.anchor_bottom = 0.5
	_tab.offset_left = -22
	_tab.offset_right = 2   # tucks the right-hand corners off the window edge
	_tab.offset_top = -28
	_tab.offset_bottom = 28


func _build_dock() -> void:
	_dock = PanelContainer.new()
	_dock.theme_type_variation = "ReviewDock"
	_dock.mouse_filter = Control.MOUSE_FILTER_STOP
	_dock.anchor_left = 1.0
	_dock.anchor_right = 1.0
	_dock.anchor_bottom = 1.0
	_dock.offset_top = MARGIN
	_dock.offset_right = -MARGIN
	_dock.offset_bottom = -MARGIN
	_dock.gui_input.connect(_dock_input)
	_root.add_child(_dock)
	var column := VBoxContainer.new()
	column.add_theme_constant_override("separation", 0)
	_dock.add_child(column)
	# Header.
	var head := _margin(column, 16, 14, 8)
	var title_row := HBoxContainer.new()
	head.add_child(title_row)
	_title = _text("Review termlings", "ReviewTitle", title_row)
	_close_x = _button("✕", "ReviewGhost", title_row, func(): hide_review())
	_close_x.tooltip_text = "Hide (⇧⌘R or Esc)"
	_counts_label = _text("", "ReviewMuted", head)
	_age_label = _text("", "ReviewMuted", head)
	var tabs_box := PanelContainer.new()
	tabs_box.theme_type_variation = "ReviewTabs"
	head.add_child(tabs_box)
	var tabs := HBoxContainer.new()
	tabs.add_theme_constant_override("separation", 2)
	tabs_box.add_child(tabs)
	var group := ButtonGroup.new()
	for key in ["check", "keep", "all"]:
		var tab := _button(key.capitalize(), "ReviewTab", tabs, func(): _set_filter(key))
		tab.toggle_mode = true
		tab.button_group = group
		tab.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		_tabs[key] = tab
	_tabs.check.tooltip_text = "Proposed close or check: the ones that need your look"
	var tools := HBoxContainer.new()
	head.add_child(tools)
	_refresh_button = _button("↻ Refresh review", "ReviewGhost", tools, _refresh_review)
	_refresh_button.tooltip_text = "Take a fresh inventory. Closing re-checks every fact against the review,\nso a stale review gets its closes refused."
	_clear_btn = _button("Select clear cases", "ReviewGhost", tools, func(): _group_decide("close", "close"))
	_clear_btn.tooltip_text = "Selects only termlings proposed for closing with clean, certain state.\nUncommitted or uncertain work must be selected one by one."
	_unselect_btn = _button("Clear selection", "ReviewGhost", tools, func(): _group_decide("", "reject"))
	_feedback = _text("", "ReviewMuted", head)
	_feedback.clip_text = false
	_feedback.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_feedback.max_lines_visible = 4
	_feedback.custom_minimum_size.x = 1
	# Card list.
	_scroll = ScrollContainer.new()
	_scroll.size_flags_vertical = Control.SIZE_EXPAND_FILL
	_scroll.horizontal_scroll_mode = ScrollContainer.SCROLL_MODE_DISABLED
	_no_focus(_scroll)
	column.add_child(_scroll)
	var list_margin := MarginContainer.new()
	list_margin.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	for side in ["margin_left", "margin_right"]:
		list_margin.add_theme_constant_override(side, 12)
	list_margin.add_theme_constant_override("margin_bottom", 12)
	_scroll.add_child(list_margin)
	_rows = VBoxContainer.new()
	_rows.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_rows.add_theme_constant_override("separation", 8)
	list_margin.add_child(_rows)
	_empty = _text("", "ReviewMuted", _rows)
	_empty.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	_empty.clip_text = false
	_empty.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_empty.custom_minimum_size = Vector2(1, 80)
	_empty.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	# Sticky footer.
	var footer := PanelContainer.new()
	footer.theme_type_variation = "ReviewFooter"
	column.add_child(footer)
	var footer_box := VBoxContainer.new()
	footer_box.add_theme_constant_override("separation", 8)
	footer.add_child(footer_box)
	var action_row := HBoxContainer.new()
	action_row.add_theme_constant_override("separation", 10)
	footer_box.add_child(action_row)
	_selected_label = _text("", "ReviewName", action_row)
	_apply_button = _button("Close selected", "ReviewPrimary", action_row, _press_apply)
	_hint = _text("", "ReviewMuted", footer_box)
	# Resize handle: a strip straddling the dock's inner (left) edge. A sibling,
	# not a child, since the PanelContainer would stretch it over the whole dock.
	_edge = Control.new()
	_edge.mouse_default_cursor_shape = Control.CURSOR_HSIZE
	_edge.mouse_filter = Control.MOUSE_FILTER_STOP
	_edge.anchor_left = 1.0
	_edge.anchor_right = 1.0
	_edge.anchor_bottom = 1.0
	_edge.offset_top = MARGIN + 16
	_edge.offset_bottom = -MARGIN - 16
	_edge.gui_input.connect(_edge_input)
	_root.add_child(_edge)
	_dock.visible = false   # built hidden, so the board isn't told it's open
	_apply_width()


func _dock_input(event: InputEvent) -> void:
	if _is_click(event):
		_active = true


# A real button press, not a wheel notch (wheels arrive as button presses too).
# Only clicks move the keyboard between the board and the dock.
func _is_click(event: InputEvent) -> bool:
	return event is InputEventMouseButton and event.pressed \
		and event.button_index in [MOUSE_BUTTON_LEFT, MOUSE_BUTTON_RIGHT, MOUSE_BUTTON_MIDDLE]


func _edge_input(event: InputEvent) -> void:
	if event is InputEventMouseButton and event.button_index == MOUSE_BUTTON_LEFT:
		_dragging_edge = event.pressed
		if not event.pressed:
			_save_settings()
		_edge.accept_event()
	elif event is InputEventMouseMotion and _dragging_edge:
		_width -= event.relative.x   # gui_input events arrive in the dock's (UI-scaled) units
		_apply_width()
		_edge.accept_event()


func _max_width() -> float:
	if _root.size.x <= 0.0:
		return 1200.0
	return maxf(WIDTH_MIN, _root.size.x * WIDTH_MAX_FRACTION)


func _apply_width() -> void:
	if _dock == null:
		return
	_width = clampf(_width, WIDTH_MIN, _max_width())
	_dock.offset_left = -MARGIN - _width
	_edge.offset_left = _dock.offset_left - 4
	_edge.offset_right = _dock.offset_left + 4
	_edge.visible = _dock.visible
	_report_dock()


func _report_dock() -> void:
	if board != null and board.has_method("review_dock"):
		board.review_dock(_width + MARGIN if is_open() else 0.0)


func _load_settings() -> void:
	var cfg := ConfigFile.new()
	if cfg.load(settings_path) == OK:
		_width = float(cfg.get_value("panel", "width", WIDTH_DEFAULT))
		_filter = str(cfg.get_value("panel", "filter", "check"))
		if not FILTERS.has(_filter):
			_filter = "check"


func _save_settings() -> void:
	var cfg := ConfigFile.new()
	cfg.set_value("panel", "width", _width)
	cfg.set_value("panel", "filter", _filter)
	cfg.save(settings_path)


# --- files and workers --------------------------------------------------------

func _read(path: String) -> Dictionary:
	var parsed = JSON.parse_string(FileAccess.get_file_as_string(path)) if FileAccess.file_exists(path) else null
	return parsed if parsed is Dictionary else {}


func _write(path: String, data: Dictionary) -> bool:
	DirAccess.make_dir_recursive_absolute(path.get_base_dir())
	var file := FileAccess.open(path + ".tmp", FileAccess.WRITE)
	if file == null:
		return false
	file.store_string(JSON.stringify(data))
	file.close()
	return DirAccess.rename_absolute(path + ".tmp", path) == OK


func _counts(data: Dictionary) -> String:
	var p: Dictionary = data.get("ptys", {})
	var slots: Dictionary = data.get("slots", {})
	return "PTYs %s / %s%s · board slots %s / %s" % [_number(p.get("used")), _number(p.get("limit")),
		" — above 85%" if p.get("warning", false) else "", _number(slots.get("used")), _number(slots.get("limit"))]


func _number(value) -> String:
	return "?" if value == null else str(int(value))


func _refresh_resources() -> void:
	var resources := _read(directory + "/resources.json")
	# Capacity is written by kitty and is available even before Python starts.
	var capacity := _read(directory + "/capacity.json")
	var pid_path := directory + "/kitty.pid"
	if FileAccess.file_exists(pid_path) and int(capacity.get("pid", -1)) == int(FileAccess.get_file_as_string(pid_path)):
		resources["slots"] = capacity
	var p: Dictionary = resources.get("ptys", {})
	_warning = p.get("warning", false)
	_counts_label.text = ("⚠ " if _warning else "") + _counts(resources)
	_counts_label.theme_type_variation = "ReviewWarn" if _warning else "ReviewMuted"
	_counts_label.tooltip_text = str(p.get("error", ""))
	_tab.text = "⚠" if _warning else "‹"
	_tab.tooltip_text = "Review termlings · ⇧⌘R\n" + _counts(resources)


func _worker_running(pid: int) -> bool:
	return OS.is_process_running(pid)


func _tick_resources(now_ms: int) -> void:
	if _probe_pid > 0:
		if _worker_running(_probe_pid):
			if now_ms - _probe_started_ms > 10000:
				_counts_label.tooltip_text = "Resource probe delayed; see " + directory + "/review-worker.log"
			return
		_probe_pid = -1
		_refresh_resources()  # Use the result now, not at the next 15-second tick.
	if not poll_resources or now_ms < _next_probe_ms:
		return
	_next_probe_ms = now_ms + 15000
	_refresh_resources()
	_probe_started_ms = now_ms
	_probe_pid = _worker(["--resources"])
	if _probe_pid <= 0:
		_counts_label.tooltip_text = "Could not start resource probe; retrying in 15 seconds."


func _worker(args: Array, quiet := false) -> int:
	# Godot can inherit a GUI PATH with no usable python3. Use the system
	# interpreter explicitly and retain startup errors instead of losing them.
	# quiet: drop stdout (a full review prints megabytes of JSON), keep errors.
	return OS.create_process("/usr/bin/env", ["KITTY_COVE_DIR=" + directory,
		"COVE_REVIEW_LOG=" + directory + "/review-worker.log", "/bin/sh", "-c",
		'exec "$@" >/dev/null 2>>"$COVE_REVIEW_LOG"' if quiet else 'exec "$@" >>"$COVE_REVIEW_LOG" 2>&1',
		"cove-review", "/usr/bin/python3", ProjectSettings.globalize_path("res://mcp/cove_review.py")] + args)


# A fresh, non-dry inventory: cove_review.py with no flags writes a new
# review-current.json (proposals only, nothing approved), which replaces the cards.
func _refresh_review() -> void:
	if _applying or _refreshing():
		return
	_refresh_from_id = str(_report.get("review_id", ""))
	_refresh_pid = _worker([], true)
	if _refresh_pid <= 0:
		_feedback.text = "Could not start the review worker."
	elif _apply_summary == "":
		_feedback.text = "Taking a fresh inventory…"
	_refresh_checks()


func _refreshing() -> bool:
	return _refresh_pid > 0 and _worker_running(_refresh_pid)


func _update_age() -> void:
	var created = _report.get("created")
	if created == null:
		_age_label.text = ""
		return
	var age := int(Time.get_unix_time_from_system() - float(created))
	var clock := Time.get_time_string_from_unix_time(int(float(created)) + int(Time.get_time_zone_from_system().bias) * 60).substr(0, 5)
	var stale := age > STALE_SECONDS
	_age_label.text = "Review from %s · %s old%s" % [clock, "%d min" % int(age / 60.0) if age >= 60 else "<1 min",
		" — refresh before closing" if stale else ""]
	_age_label.theme_type_variation = "ReviewWarn" if stale else "ReviewMuted"


func _process(delta: float) -> void:
	_tab.visible = not _dock.visible
	if _dock.visible:
		# Stop above the board's tool bar when it can't fit beside the dock.
		var inset: float = board.review_bottom_inset() if board != null and board.has_method("review_bottom_inset") else 0.0
		if _dock.offset_bottom != -MARGIN - inset:
			_dock.offset_bottom = -MARGIN - inset
			_edge.offset_bottom = -MARGIN - 16 - inset
		_thumb_elapsed += delta
		if _thumb_elapsed >= 0.25:
			_thumb_elapsed = 0.0
			_update_thumbnails()
		_check_new_report(Time.get_ticks_msec())
		if Time.get_ticks_msec() >= _age_tick_ms:
			_age_tick_ms = Time.get_ticks_msec() + 1000
			_update_age()
	if _refresh_pid > 0 and not _worker_running(_refresh_pid):
		_refresh_pid = -1
		if is_open():
			_next_report_check_ms = 0
			_check_new_report(Time.get_ticks_msec())
		# The 1 s poll may already have loaded it, so compare with the id at the start.
		if str(_read(directory + "/review-current.json").get("review_id", "")) == _refresh_from_id:
			_feedback.text = "The review worker finished without a new review; see " + directory + "/review-worker.log"
		_refresh_checks()
	if _applying and not _worker_running(_apply_pid):
		_applying = false
		var result := _read(_result_path)
		var messages: Array[String] = []
		var closed := 0
		var changed := 0
		for item in result.get("results", []):
			if item.get("closed", false):
				closed += 1
			elif str(item.get("error", "")).contains("facts changed"):
				changed += 1
			messages.append("%s: %s" % [item.get("session", ""),
				"closed · archived at " + str(item.get("archive", "")) if item.get("closed", false) else "closure not confirmed · " + str(item.get("error", "unknown error"))])
		var failed := messages.size() - closed
		var summary := str(result.get("error", "Close worker failed. No success was confirmed."))
		if not messages.is_empty():
			summary = "Closed %d of %d." % [closed, messages.size()]
			if changed > 0:
				summary += " %d not closed: their facts changed since this review (activity, screen or Git); check them and select again." % changed
			if failed > changed:
				summary += " %d not closed for other reasons — hover for why." % (failed - changed)
		_feedback.text = summary
		_apply_summary = summary   # stays up through the refresh that follows
		_feedback.tooltip_text = "\n".join(messages)
		_accepted.clear()
		_refresh_checks()
		_refresh_review()   # show what's really left, with facts the next close will match
	_tick_resources(Time.get_ticks_msec())


# A new review written while the dock is open replaces the cards. Selections
# belonged to the old facts, so they are dropped, never carried over.
func _check_new_report(now_ms: int) -> void:
	if _applying or now_ms < _next_report_check_ms:
		return
	_next_report_check_ms = now_ms + 1000
	var path := directory + "/review-current.json"
	var mtime := FileAccess.get_modified_time(path) if FileAccess.file_exists(path) else 0
	if mtime == _report_mtime:
		return
	var had := str(_report.get("review_id", ""))
	if str(_read(path).get("review_id", "")) != had:
		var reasons := _feedback.tooltip_text if _apply_summary != "" else ""
		_load_review()
		_feedback.tooltip_text = reasons
		if had != "":
			_feedback.text = (_apply_summary + " " if _apply_summary != "" else "") + "Fresh review loaded. Selections were cleared; select again."
			_apply_summary = ""
	_report_mtime = mtime


# --- open / close -------------------------------------------------------------

# Tooltips are drawn outside the scaled UI root, so scale their theme entries.
func set_ui_scale(scale: float) -> void:
	if is_equal_approx(scale, _ui_scale):
		return   # theme writes relayout every card
	_ui_scale = scale
	var pad := roundi(8 * scale)
	var box := _box(Color(0.07, 0.075, 0.085, 0.98), roundi(8 * scale), pad, roundi(5 * scale))
	_theme.set_stylebox("panel", "TooltipPanel", box)
	_theme.set_font_size("font_size", "TooltipLabel", roundi(13 * scale))


func ui_root() -> Control:
	return _root


func is_open() -> bool:
	return _dock != null and _dock.visible


# Whether Cove.gd should leave this event alone: the pointer is over the dock
# (or resizing it), or the dock has the keyboard.
func owns_event(event: InputEvent) -> bool:
	if not is_open():
		return false
	if _dragging_edge:
		return true
	if event is InputEventKey:
		return _active
	if event is InputEventMouse or event is InputEventGesture:
		if _board_button != MOUSE_BUTTON_NONE:
			if event is InputEventMouseButton and not event.pressed and event.button_index == _board_button:
				_end_board_press.call_deferred()   # after both of Cove's passes see the release
			return false
		return _dock_rect().has_point(event.position)
	return false


func _end_board_press() -> void:
	_board_button = MOUSE_BUTTON_NONE


func _dock_rect() -> Rect2:
	return _dock.get_global_rect().grow_side(SIDE_LEFT, 6)


func toggle() -> void:
	if is_open():
		hide_review()
	else:
		show_review()


# take_keys: false when an agent opens the dock, so it can't take the keyboard
# out from under whatever the user is typing.
func show_review(take_keys := true) -> void:
	if not take_keys and _refreshing():
		return   # our own refresh's review_open: never reopen a dock the user hid
	if take_keys:
		_active = true
	if is_open():
		return
	_dock.visible = true
	_apply_width()
	if not _applying:
		_load_review()
		# Closing re-checks facts against the review, and live agents' screens drift
		# within minutes, so don't offer an old review: take a fresh one straight away.
		var created = _report.get("created")
		if created == null or Time.get_unix_time_from_system() - float(created) > REFRESH_ON_OPEN_SECONDS:
			_refresh_review()


func hide_review() -> void:
	# The camera stays wherever the last selection put it.
	_dock.visible = false
	_edge.visible = false
	_active = false
	_confirming = false
	_dragging_edge = false
	_board_button = MOUSE_BUTTON_NONE
	_report_dock()


func _load_review() -> void:
	for widget in _widgets:
		_rows.remove_child(widget.row)
		widget.row.queue_free()
	_widgets.clear()
	_facts.clear()
	_accepted.clear()
	_scopes.clear()
	_selected = -1
	_confirming = false
	var path := directory + "/review-current.json"
	_report = _read(path)
	_report_mtime = FileAccess.get_modified_time(path) if FileAccess.file_exists(path) else 0
	if not _report.is_empty():
		_counts_label.text = _counts(_report)
	_feedback.text = "" if _report.is_empty() else "Nothing is preselected. Approvals expire after 30 minutes; changed facts need a new review."
	_feedback.tooltip_text = ""
	for verdict in VERDICT_ORDER:
		for fact in _report.get("inventory", []):
			if fact.get("verdict") == verdict:
				_add_card(fact)
	_update_age()
	_set_filter(_filter)


# --- cards --------------------------------------------------------------------

func _git_text(fact: Dictionary) -> String:
	var git: Dictionary = fact.get("git", {})
	if git.get("repo") == false:
		return "not a Git repository"
	if git.get("repo") == null:
		return "Git status unknown"
	return "%s · %s unpushed" % ["uncommitted changes" if git.get("dirty", false) else "clean", str(git.get("unpushed", "unknown"))]


func _idle_text(fact: Dictionary) -> String:
	var idle = fact.get("idle_seconds")
	if idle == null:
		return "idle ?"
	var minutes := int(float(idle) / 60.0)
	return "idle %dm" % minutes if minutes < 120 else "idle %dh" % int(minutes / 60.0)


func _add_card(fact: Dictionary) -> void:
	var index := _facts.size()
	_facts.append(fact)
	var verdict := str(fact.get("verdict", "check"))
	var card := PanelContainer.new()
	card.theme_type_variation = "ReviewCard"
	card.mouse_filter = Control.MOUSE_FILTER_STOP
	card.gui_input.connect(func(event): _card_input(index, event))
	card.tooltip_text = "%s\n%s · %s · %s\n%s\nRight-click for all facts" % [str(fact.get("reason", "")),
		fact.get("host", ""), _idle_text(fact), _git_text(fact), fact.get("cwd", "")]
	_rows.add_child(card)
	var row := HBoxContainer.new()
	row.add_theme_constant_override("separation", 10)
	row.mouse_filter = Control.MOUSE_FILTER_IGNORE
	card.add_child(row)
	# Thumbnail: the panel's rounded box clips the live terminal texture.
	var frame := Panel.new()
	frame.theme_type_variation = "ReviewThumb"
	frame.custom_minimum_size = Vector2(100, 50)
	frame.clip_children = CanvasItem.CLIP_CHILDREN_AND_DRAW
	frame.mouse_filter = Control.MOUSE_FILTER_IGNORE
	frame.size_flags_vertical = Control.SIZE_SHRINK_CENTER
	row.add_child(frame)
	var thumb := TextureRect.new()
	thumb.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	thumb.expand_mode = TextureRect.EXPAND_IGNORE_SIZE
	thumb.stretch_mode = TextureRect.STRETCH_KEEP_ASPECT_CENTERED
	thumb.mouse_filter = Control.MOUSE_FILTER_IGNORE
	frame.add_child(thumb)
	var text := VBoxContainer.new()
	text.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	text.add_theme_constant_override("separation", 2)
	text.mouse_filter = Control.MOUSE_FILTER_IGNORE
	row.add_child(text)
	var top := HBoxContainer.new()
	top.add_theme_constant_override("separation", 8)
	top.mouse_filter = Control.MOUSE_FILTER_IGNORE
	text.add_child(top)
	var name := str(fact.get("name", ""))
	_text(name if name != "" else str(fact.get("title", fact.get("session", ""))), "ReviewName", top)
	var pill := PanelContainer.new()
	pill.theme_type_variation = "ReviewPill" + verdict.capitalize()
	pill.mouse_filter = Control.MOUSE_FILTER_IGNORE
	pill.size_flags_vertical = Control.SIZE_SHRINK_CENTER
	top.add_child(pill)
	var pill_text := _text(verdict, "ReviewPillText" + verdict.capitalize(), pill, false)
	pill_text.clip_text = false
	pill_text.text_overrun_behavior = TextServer.OVERRUN_NO_TRIMMING   # trimming lets it shrink to nothing
	var meta := [str(fact.get("agent", "shell"))]
	if str(fact.get("project", "")) != "":
		meta.append(str(fact.project))
	meta.append(_idle_text(fact))
	var git: Dictionary = fact.get("git", {})
	if git.get("dirty", false):
		meta.append("uncommitted")
	if int(git.get("unpushed", 0) if git.get("unpushed") != null else 0) > 0:
		meta.append("%d unpushed" % int(git.unpushed))
	if git.get("repo") == null:
		meta.append("Git unknown")
	if fact.get("remote", false):
		meta.append(str(fact.get("host", "remote")))
	_text(" · ".join(meta), "ReviewMuted", text)
	_text(str(fact.get("reason", "")), "ReviewMuted", text)
	var check: Button = _no_focus(Button.new())
	check.theme_type_variation = "ReviewToggle"
	check.toggle_mode = true
	check.custom_minimum_size = Vector2(24, 24)
	check.size_flags_vertical = Control.SIZE_SHRINK_CENTER
	check.disabled = fact.get("busy", false) or not fact.get("closable", false)
	if fact.get("busy", false):
		check.tooltip_text = "Busy: it can't be closed now"
	elif not fact.get("closable", false):
		check.tooltip_text = "Can't be closed from here"
	elif fact.get("deterministic_verdict") != "close":
		check.tooltip_text = "Select to close, including uncommitted or uncertain work"
	else:
		check.tooltip_text = "Select to close"
	check.toggled.connect(_check_toggled.bind(index))
	row.add_child(check)
	_widgets.append({"row": card, "thumb": thumb, "check": check})


func _check_toggled(on: bool, index: int) -> void:
	_active = true
	_select(index)
	_set_accepted(index, on, "individual")


func _card_input(index: int, event: InputEvent) -> void:
	if not _is_click(event):
		return
	_active = true
	if event.button_index == MOUSE_BUTTON_LEFT:
		_select(index)
	elif event.button_index == MOUSE_BUTTON_RIGHT:
		_select(index)
		_show_facts(_facts[index])


func _show_facts(fact: Dictionary) -> void:
	var info := AcceptDialog.new()
	info.title = str(fact.get("session", ""))
	info.theme = _theme
	var text := TextEdit.new()
	text.editable = false
	text.text = JSON.stringify(fact, "  ")
	text.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	text.offset_bottom = -55
	info.add_child(text)
	add_child(info)
	info.confirmed.connect(info.queue_free)
	info.canceled.connect(info.queue_free)
	info.popup_centered(Vector2i(850, 600))


func _visible_indices() -> Array:
	var verdicts: Array = FILTERS[_filter]
	var out := []
	for i in _facts.size():
		if _facts[i].get("verdict") in verdicts:
			out.append(i)
	return out


func _set_filter(key: String) -> void:
	_filter = key
	var counts := {}
	for f in _facts:
		counts[f.get("verdict")] = counts.get(f.get("verdict"), 0) + 1
	for k in _tabs:
		var n := 0
		for v in FILTERS[k]:
			n += counts.get(v, 0)
		_tabs[k].text = "%s  %d" % [k.capitalize(), n]
		_tabs[k].set_pressed_no_signal(k == key)
	for i in _widgets.size():
		_widgets[i].row.visible = _facts[i].get("verdict") in FILTERS[key]
	if _selected != -1 and not _widgets[_selected].row.visible:
		_selected = -1
		_style_cards()
	if _report.is_empty():
		_empty.text = "No review yet.\nAsk Claude or Codex to run review_termlings."
	else:
		_empty.text = "Nothing in this tab."
	_empty.visible = _visible_indices().is_empty()
	_save_settings()
	_refresh_checks()


func _update_thumbnails() -> void:
	if board == null:
		return
	var view := _scroll.get_global_rect()
	for i in _widgets.size():
		var widget: Dictionary = _widgets[i]
		if not widget.row.visible or not widget.row.get_global_rect().intersects(view):
			continue
		var sprite = board.review_thumbnail(str(_facts[i].get("session", "")))
		if sprite != null:
			widget.thumb.texture = sprite.texture
			widget.thumb.flip_v = sprite.flip_v
			widget.thumb.material = sprite.material


func _style_cards() -> void:
	for i in _widgets.size():
		_widgets[i].row.theme_type_variation = "ReviewCardSelected" if i == _selected else "ReviewCard"


# Moving the selection shows that termling on the board: the camera flies there
# and it gets a highlight. Nothing is approved, and its terminal is not focused.
func _select(index: int) -> void:
	if index < 0 or index >= _facts.size():
		return
	var moved := index != _selected
	_selected = index
	_style_cards()
	_scroll.ensure_control_visible(_widgets[_selected].row)
	if moved and board != null:
		var session := str(_facts[_selected].get("session", ""))
		if board.has_method("review_focus"):
			board.review_focus(session, _dock.get_global_rect().position.x)
		else:
			board.review_highlight(session)


func _step(direction: int) -> void:
	var order := _visible_indices()
	if order.is_empty():
		return
	var at := order.find(_selected)
	if at == -1:
		_select(order[0] if direction > 0 else order[-1])
	else:
		_select(order[clampi(at + direction, 0, order.size() - 1)])


# --- keyboard -----------------------------------------------------------------

func _is_toggle_chord(event: InputEvent) -> bool:
	return event is InputEventKey and event.pressed and not event.echo and event.shift_pressed \
		and (event.meta_pressed or event.ctrl_pressed) and event.keycode == KEY_R


func _input(event: InputEvent) -> void:
	if _is_toggle_chord(event):
		toggle()
		get_viewport().set_input_as_handled()
		return
	if not is_open():
		return
	# A click on the board hands the keyboard back to it; the dock stays open.
	if _is_click(event):
		_active = _dock_rect().has_point(event.position)
		if not _active and _board_button == MOUSE_BUTTON_NONE:
			_board_button = event.button_index
		return
	if _active and _key_input(event):
		get_viewport().set_input_as_handled()


func _key_input(event: InputEvent) -> bool:
	if not (event is InputEventKey and event.pressed):
		return false
	if event.keycode == KEY_ESCAPE:
		if _confirming:
			_confirming = false
			_refresh_checks()
		else:
			hide_review()
		return true
	if _applying:
		return event.keycode in [KEY_UP, KEY_DOWN, KEY_J, KEY_K, KEY_SPACE, KEY_ENTER, KEY_KP_ENTER]
	match event.keycode:
		KEY_J, KEY_DOWN: _step(1)
		KEY_K, KEY_UP: _step(-1)
		KEY_SPACE:
			if _selected != -1 and not event.echo:
				_set_accepted(_selected, not _accepted.get(_facts[_selected].session, false), "individual")
		KEY_ENTER, KEY_KP_ENTER:
			if not event.echo:
				_press_apply()
		_: return false
	return true


# --- selection and apply (safety rules unchanged) -----------------------------

func _set_accepted(index: int, on: bool, scope: String) -> void:
	if _applying:
		return
	var fact: Dictionary = _facts[index]
	if on and (fact.get("busy", false) or not fact.get("closable", false)):
		_refresh_checks()
		return
	_accepted[fact.session] = on
	_scopes[fact.session] = scope
	_confirming = false
	_refresh_checks()


func _selected_count() -> int:
	var n := 0
	for session in _accepted:
		if _accepted[session]:
			n += 1
	return n


func _refresh_checks() -> void:
	for i in _widgets.size():
		var on: bool = _accepted.get(_facts[i].session, false)
		_widgets[i].check.set_pressed_no_signal(on)
		_widgets[i].check.text = "✓" if on else ""
	var n := _selected_count()
	var clear := 0
	for f in _facts:
		if f.get("verdict") == "close" and f.get("deterministic_verdict") == "close":
			clear += 1
	_clear_btn.visible = clear > 0
	_clear_btn.text = "Select clear cases (%d)" % clear
	_unselect_btn.visible = n > 0
	_selected_label.text = "%d selected" % n
	_apply_button.disabled = n == 0 or _applying or _refreshing()
	_refresh_button.disabled = _applying or _refreshing()
	_refresh_button.text = "↻ Refreshing…" if _refreshing() else "↻ Refresh review"
	if _applying:
		_apply_button.text = "Closing…"
	elif _confirming:
		_apply_button.text = "Confirm: close %d" % n
	else:
		_apply_button.text = "Close %d selected" % n
	if _confirming:
		_hint.text = "Enter or click again to close %d · Esc cancels" % n
	else:
		_hint.text = "↑↓ move · space select · ⏎ close · esc hide"


func _group_decide(verdict: String, decision: String) -> void:
	for i in _facts.size():
		var fact: Dictionary = _facts[i]
		if verdict == "" or fact.get("verdict") == verdict:
			if decision == "close" and fact.get("deterministic_verdict") != "close":
				continue
			if decision == "reject" and not _accepted.has(fact.session):
				continue
			_set_accepted(i, decision == "close", "group")


func _press_apply() -> void:
	if _applying or _refreshing() or _report.is_empty():
		return   # (a refresh is about to replace these facts; Python would refuse)
	if _selected_count() == 0:
		_feedback.text = "No closures selected. All termlings remain open."
		return
	if not _confirming:
		_confirming = true
		_refresh_checks()
		return
	_confirming = false
	_apply()


func _decide(fact: Dictionary, decision: String, scope: String) -> bool:
	var review_id := str(_report.get("review_id", ""))
	var session := str(fact.get("session", ""))
	if review_id.length() != 32 or not review_id.is_valid_hex_number(false) or not session.begins_with("cove-") or not session.trim_prefix("cove-").is_valid_int():
		return false
	return _write(directory + "/reviews/" + review_id + "." + session + ".approval.json", {
		"review_id": review_id, "fingerprint": fact.get("fingerprint"), "decision": decision,
		"scope": scope, "ts": Time.get_unix_time_from_system()})


func _apply() -> void:
	if _applying or _report.is_empty():
		return
	var ids: Array[String] = []
	for fact in _facts:
		var accepted: bool = _accepted.get(fact.session, false)
		if not accepted and not str(fact.session).begins_with("cove-"):
			continue  # Embedded pages/apps have no abduco session or approval.
		if not _decide(fact, "close" if accepted else "reject", _scopes.get(fact.session, "individual")):
			_feedback.text = "Could not save approvals; nothing was submitted."
			return
		if accepted:
			ids.append(fact.session)
	if ids.is_empty():
		_feedback.text = "No closures accepted. All termlings remain open."
		return
	var request := directory + "/reviews/apply-" + str(Time.get_ticks_usec()) + ".json"
	_result_path = request + ".result.json"
	if not _write(request, {"ids": ids, "review_id": _report.review_id}):
		_feedback.text = "Could not save close request."
		return
	_apply_pid = _worker(["--apply", request])
	_applying = _apply_pid > 0
	_feedback.text = "Archiving and rechecking selected termlings…" if _applying else "Could not start close worker."
	_refresh_checks()
