# User-only review surface. No RPC command grants approval.
extends CanvasLayer

var directory := "/tmp/cove"
var poll_resources := true
var _button: Button
var _dialog: AcceptDialog
var _rows: VBoxContainer
var _report := {}
var _elapsed := 15.0
var _probe_pid := -1
var _feedback: Label


func _ready() -> void:
	layer = 30
	_button = Button.new()
	_button.text = "Review termlings"
	_button.position = Vector2(16, 56)
	_button.pressed.connect(show_review)
	add_child(_button)
	_dialog = AcceptDialog.new()
	_dialog.title = "Review termlings — approvals expire after 30 minutes"
	_dialog.size = Vector2i(960, 700)
	_dialog.ok_button_text = "Done"
	add_child(_dialog)
	var scroll := ScrollContainer.new()
	scroll.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	scroll.offset_bottom = -55
	_dialog.add_child(scroll)
	_rows = VBoxContainer.new()
	_rows.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	scroll.add_child(_rows)


func _read(path: String) -> Dictionary:
	var parsed = JSON.parse_string(FileAccess.get_file_as_string(path)) if FileAccess.file_exists(path) else null
	return parsed if parsed is Dictionary else {}


func _process(delta: float) -> void:
	_elapsed += delta
	if _elapsed < 15.0:
		return
	_elapsed = 0.0
	var resources := _read(directory + "/resources.json")
	var p: Dictionary = resources.get("ptys", {})
	var slots: Dictionary = resources.get("slots", {})
	var warning := "⚠ " if p.get("warning", false) else ""
	_button.text = "%sReview termlings · PTYs %s/%s · slots %s/%s" % [warning,
		str(p.get("used", "?")), str(p.get("limit", "?")), str(slots.get("used", "?")), str(slots.get("limit", "?"))]
	_button.modulate = Color(1.0, 0.65, 0.3) if p.get("warning", false) else Color.WHITE
	if poll_resources and (_probe_pid < 0 or not OS.is_process_running(_probe_pid)):
		_probe_pid = OS.create_process("/usr/bin/env", ["python3", ProjectSettings.globalize_path("res://mcp/cove_review.py"), "--resources"])


func _label(text: String) -> Label:
	var label := Label.new()
	label.text = text
	label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	label.custom_minimum_size.x = 880
	_rows.add_child(label)
	return label


func show_review() -> void:
	for child in _rows.get_children():
		_rows.remove_child(child)
		child.queue_free()
	_report = _read(directory + "/review-current.json")
	if _report.is_empty():
		_label("Ask Claude or Codex to run review_termlings. Nothing is closed by a proposal.")
	else:
		_label("Approve closing or reject each proposal below. The reviewing agent then calls close_termlings. Changed facts require a new review. Busy termlings cannot be closed here.")
		_feedback = _label("")
		for verdict in ["close", "keep", "check"]:
			_label(verdict.to_upper())
			var group := HBoxContainer.new()
			_rows.add_child(group)
			var accept := Button.new()
			accept.text = "Approve clear close proposals" if verdict == "close" else "Accept group: keep open"
			accept.pressed.connect(func(): _group_decide(verdict, "close" if verdict == "close" else "reject"))
			group.add_child(accept)
			var reject := Button.new()
			reject.text = "Reject group closing"
			reject.pressed.connect(func(): _group_decide(verdict, "reject"))
			group.add_child(reject)
			for fact in _report.get("inventory", []):
				if fact.get("verdict") != verdict:
					continue
				_label("%s · %s · %s\n%s\n%s · last activity: %s" % [fact.get("name", ""), fact.get("session", ""), fact.get("host", ""), fact.get("reason", ""), fact.get("cwd", ""), str(fact.get("last_activity"))])
				var details := Button.new()
				details.text = "Show facts and screen"
				details.pressed.connect(func():
					var info := AcceptDialog.new()
					info.title = str(fact.get("session", ""))
					info.size = Vector2i(850, 600)
					var text := TextEdit.new()
					text.editable = false
					text.text = JSON.stringify(fact, "  ")
					text.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
					text.offset_bottom = -55
					info.add_child(text)
					add_child(info)
					info.confirmed.connect(info.queue_free)
					info.canceled.connect(info.queue_free)
					info.popup_centered())
				_rows.add_child(details)
				var row := HBoxContainer.new()
				_rows.add_child(row)
				var close_button := Button.new()
				close_button.text = "Close this termling (including dirty/uncertain work)" if fact.get("deterministic_verdict") != "close" else "Approve closing this termling"
				close_button.disabled = fact.get("busy", false) or not fact.get("closable", false)
				close_button.pressed.connect(func(): _decide(fact, "close", "individual"))
				row.add_child(close_button)
				var keep := Button.new()
				keep.text = "Keep open / reject closing"
				keep.pressed.connect(func(): _decide(fact, "reject", "individual"))
				row.add_child(keep)
	_dialog.popup_centered()


func _group_decide(verdict: String, decision: String) -> void:
	for fact in _report.get("inventory", []):
		if fact.get("verdict") == verdict:
			if decision == "close" and (fact.get("deterministic_verdict") != "close" or not fact.get("closable", false)):
				continue
			_decide(fact, decision, "group")


func _decide(fact: Dictionary, decision: String, scope: String) -> void:
	# Per-session files avoid merging concurrent decisions. Review/fact hashes
	# prevent a later review or changed termling from inheriting this approval.
	var review_id := str(_report.get("review_id", ""))
	var session := str(fact.get("session", ""))
	if not review_id.is_valid_hex_number(false) or not session.begins_with("cove-") or not session.trim_prefix("cove-").is_valid_int():
		return
	var path := directory + "/reviews/" + review_id + "." + session + ".approval.json"
	DirAccess.make_dir_recursive_absolute(directory + "/reviews")
	var file := FileAccess.open(path + ".tmp", FileAccess.WRITE)
	if file == null:
		return
	file.store_string(JSON.stringify({"review_id": review_id, "fingerprint": fact.get("fingerprint"),
		"decision": decision, "scope": scope, "ts": Time.get_unix_time_from_system()}))
	file.close()
	if DirAccess.rename_absolute(path + ".tmp", path) == OK and _feedback != null:
		_feedback.text = "%s: %s recorded. Ask the reviewing agent to close approved sessions." % [session, decision]
