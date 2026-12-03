# Native review sheet. Python owns inventory, classification, archive and close.
# Only explicit mouse/keyboard actions here create user approvals.
extends CanvasLayer

var directory := "/tmp/cove"
var poll_resources := true
var board: Node = null
var _button: Button
var _dialog: AcceptDialog
var _rows: VBoxContainer
var _scroll: ScrollContainer
var _header: Label
var _feedback: TextEdit
var _report := {}
var _facts: Array = []
var _widgets: Array = []
var _accepted := {}
var _scopes := {}
var _selected := 0
var _next_probe_ms := 0
var _probe_started_ms := 0
var _thumb_elapsed := 0.0
var _probe_pid := -1
var _apply_pid := -1
var _result_path := ""
var _applying := false
var _apply_button: Button


func _ready() -> void:
	layer = 30
	_button = Button.new()
	_button.text = "Review termlings · ⇧⌘R"
	_button.position = Vector2(16, 56)
	_button.pressed.connect(show_review)
	add_child(_button)
	_dialog = AcceptDialog.new()
	_dialog.title = "Review termlings"
	_dialog.exclusive = true
	_dialog.ok_button_text = "Dismiss"
	_dialog.window_input.connect(_key_input)
	add_child(_dialog)
	var content := VBoxContainer.new()
	content.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	content.offset_bottom = -55
	_dialog.add_child(content)
	_header = Label.new()
	content.add_child(_header)
	var help := Label.new()
	help.text = "j/k: select · space: accept/reject closing · Enter: apply · Esc: dismiss. No rows are preselected."
	content.add_child(help)
	_feedback = TextEdit.new()
	_feedback.editable = false
	_feedback.wrap_mode = TextEdit.LINE_WRAPPING_BOUNDARY
	_feedback.custom_minimum_size.y = 90
	content.add_child(_feedback)
	_apply_button = Button.new()
	_apply_button.text = "Apply accepted closures"
	_apply_button.pressed.connect(_apply)
	content.add_child(_apply_button)
	_scroll = ScrollContainer.new()
	_scroll.size_flags_vertical = Control.SIZE_EXPAND_FILL
	content.add_child(_scroll)
	_rows = VBoxContainer.new()
	_rows.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_scroll.add_child(_rows)
	_refresh_resources()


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


func _process(delta: float) -> void:
	_thumb_elapsed += delta
	if _dialog.visible and _thumb_elapsed >= 0.25:
		_thumb_elapsed = 0.0
		_update_thumbnails()
	if _applying and not OS.is_process_running(_apply_pid):
		_applying = false
		_apply_button.disabled = false
		var result := _read(_result_path)
		var messages: Array[String] = []
		for item in result.get("results", []):
			messages.append("%s: %s" % [item.get("session", ""),
				"closed · archived at " + str(item.get("archive", "")) if item.get("closed", false) else "closure not confirmed · " + str(item.get("error", "unknown error"))])
		_feedback.text = "\n".join(messages) if not messages.is_empty() else str(result.get("error", "Close worker failed. No success was confirmed."))
		_accepted.clear()
		_refresh_checks()
	_tick_resources(Time.get_ticks_msec())


func _refresh_resources() -> void:
	var resources := _read(directory + "/resources.json")
	# Capacity is written by kitty and is available even before Python starts.
	var capacity := _read(directory + "/capacity.json")
	var pid_path := directory + "/kitty.pid"
	if FileAccess.file_exists(pid_path) and int(capacity.get("pid", -1)) == int(FileAccess.get_file_as_string(pid_path)):
		resources["slots"] = capacity
	var p: Dictionary = resources.get("ptys", {})
	_button.text = ("⚠ " if p.get("warning", false) else "") + "Review termlings · " + _counts(resources)
	_button.modulate = Color(1.0, 0.65, 0.3) if p.get("warning", false) else Color.WHITE
	_button.tooltip_text = str(p.get("error", ""))
	if _dialog.visible:
		_header.text = _counts(resources)


func _worker_running(pid: int) -> bool:
	return OS.is_process_running(pid)


func _tick_resources(now_ms: int) -> void:
	if _probe_pid > 0:
		if _worker_running(_probe_pid):
			if now_ms - _probe_started_ms > 10000:
				_button.tooltip_text = "Resource probe delayed; see " + directory + "/review-worker.log"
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
		_button.tooltip_text = "Could not start resource probe; retrying in 15 seconds."


func _worker(args: Array) -> int:
	# Godot can inherit a GUI PATH with no usable python3. Use the system
	# interpreter explicitly and retain startup errors instead of losing them.
	return OS.create_process("/usr/bin/env", ["KITTY_COVE_DIR=" + directory,
		"COVE_REVIEW_LOG=" + directory + "/review-worker.log", "/bin/sh", "-c",
		'exec "$@" >>"$COVE_REVIEW_LOG" 2>&1', "cove-review", "/usr/bin/python3",
		ProjectSettings.globalize_path("res://mcp/cove_review.py")] + args)



func is_open() -> bool:
	return _dialog != null and _dialog.visible


func _label(text: String, parent: Node) -> Label:
	var label := Label.new()
	label.text = text
	label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	parent.add_child(label)
	return label


func _git_text(fact: Dictionary) -> String:
	var git: Dictionary = fact.get("git", {})
	if git.get("repo") == false:
		return "not a Git repository"
	if git.get("repo") == null:
		return "Git status unknown"
	return "%s · %s unpushed" % ["uncommitted changes" if git.get("dirty", false) else "clean", str(git.get("unpushed", "unknown"))]


func show_review() -> void:
	if _applying:
		_dialog.popup_centered()
		return
	for child in _rows.get_children():
		_rows.remove_child(child)
		child.queue_free()
	_widgets.clear()
	_facts.clear()
	_accepted.clear()
	_scopes.clear()
	_selected = 0
	_report = _read(directory + "/review-current.json")
	_header.text = _counts(_report)
	_feedback.text = "Ask Claude or Codex to run review_termlings." if _report.is_empty() else "Approvals expire after 30 minutes. Changed facts require a new review."
	for verdict in ["close", "check", "keep"]:
		var group := HBoxContainer.new()
		_rows.add_child(group)
		_label(verdict.to_upper(), group)
		var accept := Button.new()
		accept.text = "Accept group: close clear cases" if verdict == "close" else "Accept group: keep open"
		accept.pressed.connect(func(): _group_decide(verdict, "close" if verdict == "close" else "reject"))
		group.add_child(accept)
		var reject := Button.new()
		reject.text = "Reject group closing"
		reject.pressed.connect(func(): _group_decide(verdict, "reject"))
		group.add_child(reject)
		for fact in _report.get("inventory", []):
			if fact.get("verdict") != verdict:
				continue
			_add_row(fact)
	var viewport_size := get_viewport().get_visible_rect().size
	_dialog.popup_centered(Vector2i(mini(1180, int(viewport_size.x * 0.9)), mini(850, int(viewport_size.y * 0.9))))


func _add_row(fact: Dictionary) -> void:
	var index := _facts.size()
	_facts.append(fact)
	var row := HBoxContainer.new()
	row.custom_minimum_size.y = 110
	_rows.add_child(row)
	row.mouse_entered.connect(func(): _select(index))
	var thumb := TextureRect.new()
	thumb.custom_minimum_size = Vector2(160, 90)
	thumb.expand_mode = TextureRect.EXPAND_IGNORE_SIZE
	thumb.stretch_mode = TextureRect.STRETCH_KEEP_ASPECT_CENTERED
	thumb.mouse_filter = Control.MOUSE_FILTER_PASS
	thumb.mouse_entered.connect(func(): _select(index))
	row.add_child(thumb)
	var text := VBoxContainer.new()
	text.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	row.add_child(text)
	var title := _label("%s · %s · %s" % [fact.get("name", ""), fact.get("agent", "shell"), fact.get("project", "")], text)
	title.mouse_filter = Control.MOUSE_FILTER_PASS
	title.mouse_entered.connect(func(): _select(index))
	var idle = fact.get("idle_seconds")
	_label("%s · idle %s · %s" % [fact.get("host", ""), "unknown" if idle == null else "%d min" % int(float(idle) / 60.0), _git_text(fact)], text)
	_label(str(fact.get("reason", "")), text)
	var controls := HBoxContainer.new()
	text.add_child(controls)
	var check := CheckBox.new()
	check.text = "Close this termling, including uncertain work" if fact.get("deterministic_verdict") != "close" else "Accept closing"
	check.disabled = fact.get("busy", false) or not fact.get("closable", false)
	check.toggled.connect(func(on): _set_accepted(index, on, "individual"))
	controls.add_child(check)
	var reject := Button.new()
	reject.text = "Keep open"
	reject.pressed.connect(func(): _set_accepted(index, false, "individual"))
	controls.add_child(reject)
	var details := Button.new()
	details.text = "Facts / screen"
	details.pressed.connect(func(): _show_facts(fact))
	controls.add_child(details)
	_widgets.append({"row": row, "thumb": thumb, "check": check})


func _show_facts(fact: Dictionary) -> void:
	var info := AcceptDialog.new()
	info.title = str(fact.get("session", ""))
	var text := TextEdit.new()
	text.editable = false
	text.text = JSON.stringify(fact, "  ")
	text.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	text.offset_bottom = -55
	info.add_child(text)
	_dialog.add_child(info)
	info.confirmed.connect(info.queue_free)
	info.canceled.connect(info.queue_free)
	info.popup_centered(Vector2i(850, 600))


func _update_thumbnails() -> void:
	if board == null:
		return
	for i in _widgets.size():
		var widget: Dictionary = _widgets[i]
		if not widget.row.get_global_rect().intersects(_scroll.get_global_rect()):
			continue
		var sprite = board.review_thumbnail(str(_facts[i].get("session", "")))
		if sprite != null:
			widget.thumb.texture = sprite.texture
			widget.thumb.flip_v = sprite.flip_v
			widget.thumb.material = sprite.material


func _select(index: int) -> void:
	if _facts.is_empty():
		return
	_selected = posmod(index, _facts.size())
	for i in _widgets.size():
		_widgets[i].row.modulate = Color(0.65, 0.85, 1.0) if i == _selected else Color.WHITE
	_scroll.ensure_control_visible(_widgets[_selected].row)
	if board != null:
		board.review_highlight(str(_facts[_selected].get("session", "")))


func _key_input(event: InputEvent) -> void:
	if not (event is InputEventKey and event.pressed) or _applying:
		return
	match event.keycode:
		KEY_J, KEY_DOWN: _select(_selected + 1)
		KEY_K, KEY_UP: _select(_selected - 1)
		KEY_SPACE:
			if not _facts.is_empty():
				_set_accepted(_selected, not _accepted.get(_facts[_selected].session, false), "individual")
		KEY_ENTER, KEY_KP_ENTER: _apply()
		_: return
	_dialog.set_input_as_handled()


func _set_accepted(index: int, on: bool, scope: String) -> void:
	if _applying:
		return
	var fact: Dictionary = _facts[index]
	if on and (fact.get("busy", false) or not fact.get("closable", false)):
		return
	_accepted[fact.session] = on
	_scopes[fact.session] = scope
	_refresh_checks()


func _refresh_checks() -> void:
	for i in _widgets.size():
		_widgets[i].check.set_pressed_no_signal(_accepted.get(_facts[i].session, false))


func _group_decide(verdict: String, decision: String) -> void:
	for i in _facts.size():
		var fact: Dictionary = _facts[i]
		if fact.get("verdict") == verdict:
			if decision == "close" and fact.get("deterministic_verdict") != "close":
				continue
			_set_accepted(i, decision == "close", "group")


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
	_apply_button.disabled = _applying
	_feedback.text = "Archiving and rechecking accepted termlings…" if _applying else "Could not start close worker."
