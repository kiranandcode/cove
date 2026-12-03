extends SceneTree

const Review := preload("res://scripts/TermlingReview.gd")

class TestReview extends Review:
	var worker_args: Array = []
	var running := false
	func _worker_running(_pid: int) -> bool:
		return running
	func _worker(args: Array, _quiet := false) -> int:
		worker_args = args
		return 99999999  # Never launch a close worker in this synthetic UI test.

class FakeBoard extends Node:
	var focused: Array = []
	var dock_widths: Array = []
	func review_focus(session: String, _dock_left: float) -> void:
		focused.append(session)
	func review_highlight(_session: String) -> void:
		pass
	func review_thumbnail(_session: String):
		return null
	func review_dock(width: float) -> void:
		dock_widths.append(width)
	func review_bottom_inset() -> float:
		return 0.0

func _init() -> void:
	call_deferred("_run")

func _run() -> void:
	root.size = Vector2i(1280, 900)
	var panel := TestReview.new()
	panel.directory = "/tmp/cove-review-ui-test-" + str(OS.get_process_id())
	panel.poll_resources = false
	panel.settings_path = panel.directory + "/panel.cfg"
	assert(panel._write(panel.directory + "/capacity.json", {"pid": 700, "used": 261, "limit": 1024}))
	var pid_file := FileAccess.open(panel.directory + "/kitty.pid", FileAccess.WRITE)
	pid_file.store_string("700")
	pid_file.close()
	var board := FakeBoard.new()
	panel.board = board
	root.add_child(board)
	root.add_child(panel)
	assert(panel._counts_label.text.contains("board slots 261 / 1024"), "Show kitty capacity before the worker finishes")
	panel.poll_resources = true
	panel._tick_resources(0)
	assert(panel.worker_args == ["--resources"])
	assert(panel._write(panel.directory + "/resources.json", {"ptys": {"used": 522, "limit": 999}}))
	panel._tick_resources(1)
	assert(panel._counts_label.text.contains("PTYs 522 / 999"), "Refresh on completion, not after another interval")
	panel.worker_args.clear()
	panel._tick_resources(15000)
	assert(panel.worker_args == ["--resources"], "Poll by wall time even if no frame delta accumulated")
	panel._probe_pid = -1
	panel.poll_resources = false
	var review_id := "abcdef0123456789abcdef0123456789"
	var safe := {"session": "cove-1", "fingerprint": "a", "verdict": "close", "deterministic_verdict": "close", "closable": true, "busy": false}
	var dirty := {"session": "cove-2", "fingerprint": "b", "verdict": "close", "deterministic_verdict": "check", "closable": true, "busy": false}
	assert(panel._write(panel.directory + "/review-current.json", {"review_id": review_id, "inventory": [safe, dirty]}))
	assert(not panel.is_open())
	assert(board.dock_widths.size() > 0 and board.dock_widths.max() == 0.0, "A hidden dock never tells the board it's open")
	assert(not panel._edge.visible, "No resize strip while hidden")
	# ⇧⌘R toggles the dock open and gives it the keyboard.
	var chord := InputEventKey.new()
	chord.pressed = true
	chord.shift_pressed = true
	chord.meta_pressed = true
	chord.keycode = KEY_R
	panel._input(chord)
	assert(panel.is_open() and panel._active)
	assert(panel.worker_args == [], "Opening a review with no age (or an old one) takes a fresh one")
	assert(panel._selected == -1 and panel._selected_count() == 0, "Opening selects and approves nothing")
	panel._set_filter("all")
	# The board stays usable beside the dock: a click on the board hands keys back,
	# and a drag that starts on the board keeps its events even over the dock.
	var dock_point := panel._dock.get_global_rect().get_center()
	var click := InputEventMouseButton.new()
	click.button_index = MOUSE_BUTTON_LEFT
	click.pressed = true
	click.position = Vector2(20, 20)
	panel._input(click)
	assert(not panel._active and panel.is_open())
	var motion := InputEventMouseMotion.new()
	motion.position = dock_point
	assert(not panel.owns_event(motion), "A board drag keeps its events over the dock")
	click.pressed = false
	click.position = dock_point
	assert(not panel.owns_event(click))
	panel._end_board_press()
	assert(panel.owns_event(motion), "Pointer over the dock belongs to the dock")
	click.pressed = true
	panel._input(click)
	assert(panel._active, "Clicking the dock gives it the keyboard")
	panel._active = false
	var wheel := InputEventMouseButton.new()
	wheel.button_index = MOUSE_BUTTON_WHEEL_DOWN
	wheel.pressed = true
	wheel.position = dock_point
	panel._input(wheel)
	panel._dock_input(wheel)
	assert(not panel._active, "Scrolling the dock doesn't take the keyboard from a terminal")
	panel._active = true
	panel._group_decide("close", "close")
	assert(panel._accepted.get("cove-1", false))
	assert(not panel._accepted.get("cove-2", false), "Group selection must skip dirty/uncertain work")
	var prefix := panel.directory + "/reviews/" + review_id
	assert(not FileAccess.file_exists(prefix + ".cove-1.approval.json"), "Selecting is not applying")
	# Actual keyboard navigation: down twice reaches the second card (moving never
	# approves), space accepts it individually.
	var key := InputEventKey.new()
	key.pressed = true
	key.keycode = KEY_DOWN
	panel._key_input(key)
	panel._key_input(key)
	assert(panel._selected == 1)
	assert(not panel._accepted.get("cove-2", false), "Moving the selection approves nothing")
	assert(board.focused == ["cove-1", "cove-2"], "Each selection move shows that termling on the board")
	assert(board.dock_widths[-1] > 0.0, "The board is told the dock's width")
	key.keycode = KEY_SPACE
	panel._key_input(key)
	assert(panel._accepted.get("cove-2", false))
	panel._set_accepted(0, false, "individual")
	# Enter asks first; Esc backs out of the confirm without closing the dock.
	key.keycode = KEY_ENTER
	panel._key_input(key)
	assert(panel._confirming and not "--apply" in panel.worker_args, "Enter asks before applying")
	key.keycode = KEY_ESCAPE
	panel._key_input(key)
	assert(not panel._confirming and panel.is_open())
	key.keycode = KEY_ENTER
	panel._key_input(key)
	panel._key_input(key)
	assert(panel.worker_args[0] == "--apply")
	var request := panel._read(panel.worker_args[1])
	assert(request.ids == ["cove-2"], "Only accepted sessions reach Python")
	var approval := panel._read(prefix + ".cove-2.approval.json")
	assert(approval.scope == "individual" and approval.decision == "close")
	assert(panel._read(prefix + ".cove-1.approval.json").decision == "reject")
	# Python refuses a close whose facts drifted since the review: say so plainly
	# and take a fresh inventory instead of leaving the stale sheet up.
	assert(panel._write(panel._result_path, {"results": [{"session": "cove-2", "closed": false, "error": "missing approval or facts changed"}]}))
	panel._process(0.0)
	assert(not panel._applying and panel._feedback.text.contains("facts changed since this review"), panel._feedback.text)
	assert(panel.worker_args == [], "A refused close triggers a fresh review")
	panel._refresh_pid = -1
	panel._applying = true
	assert(panel._write(panel._result_path, {"results": [{"session": "cove-1", "closed": false, "error": "missing approval or facts changed"}, {"session": "cove-2", "closed": false, "error": "archive failed"}]}))
	panel._process(0.0)
	assert(panel._feedback.text.contains("facts changed") and panel._feedback.text.contains("1 not closed for other reasons"), panel._feedback.text)
	assert(panel._feedback.tooltip_text.contains("archive failed"))
	panel._report["created"] = Time.get_unix_time_from_system() - 3600
	panel._update_age()
	assert(panel._age_label.text.contains("refresh before closing"))
	panel._accepted.clear()
	# Busy work refuses selection; Enter can't apply while a refresh is replacing the facts.
	panel._facts[0]["busy"] = true
	panel._set_accepted(0, true, "individual")
	assert(not panel._accepted.get("cove-1", false), "Busy termlings cannot be selected")
	panel._facts[0]["busy"] = false
	panel._set_accepted(1, true, "individual")
	panel.running = true
	panel._refresh_pid = 4242
	panel.worker_args.clear()
	key.keycode = KEY_ENTER
	panel._key_input(key)
	panel._key_input(key)
	assert(not panel._confirming and panel.worker_args.is_empty(), "No apply while a refresh runs")
	# Our own refresh's review_open can't reopen a dock the user hid.
	panel.hide_review()
	panel.show_review(false)
	assert(not panel.is_open(), "A background refresh never reopens the dock")
	panel.show_review()
	panel.running = false
	# A refresh whose review the 1 s poll already loaded still counts as a success.
	panel._refresh_from_id = "abcdef0123456789abcdef0123456789"
	assert(panel._write(panel.directory + "/review-current.json", {"review_id": "fedcba9876543210fedcba9876543210", "created": Time.get_unix_time_from_system(), "inventory": [safe, dirty]}))
	panel._load_review()
	panel._process(0.0)
	assert(panel._refresh_pid == -1 and not panel._feedback.text.contains("without a new review"), panel._feedback.text)
	# A new review replaces the cards and drops every selection.
	assert(panel._write(panel.directory + "/review-current.json", {"review_id": "0123456789abcdef0123456789abcdef", "created": Time.get_unix_time_from_system(), "inventory": [safe, dirty]}))
	panel._report_mtime = -1
	panel._next_report_check_ms = 0
	panel._check_new_report(1)
	assert(panel._selected_count() == 0 and panel._report.review_id.begins_with("0123"), "A new review clears selections")
	panel._refresh_checks()
	# Exercise the bound group button callback.
	assert(panel._clear_btn.visible and panel._clear_btn.text == "Select clear cases (1)")
	panel._clear_btn.pressed.emit()
	assert(panel._scopes["cove-1"] == "group" and not panel._accepted.get("cove-2", false))
	# Filter tabs: "check" holds close+check proposals, "keep" none here.
	panel._set_filter("keep")
	assert(not panel._widgets[0].row.visible and panel._empty.visible)
	panel._set_filter("check")
	assert(panel._widgets[0].row.visible and panel._widgets[1].row.visible)
	# Esc (and ⇧⌘R) hide the dock again.
	key.keycode = KEY_ESCAPE
	panel._key_input(key)
	assert(not panel.is_open())
	panel._input(chord)
	assert(panel.is_open())
	panel._input(chord)
	assert(not panel.is_open())
	for file in DirAccess.get_files_at(panel.directory + "/reviews"):
		DirAccess.remove_absolute(panel.directory + "/reviews/" + file)
	DirAccess.remove_absolute(panel.directory + "/reviews")
	for resource in ["review-current.json", "capacity.json", "kitty.pid", "resources.json", "panel.cfg"]:
		DirAccess.remove_absolute(panel.directory + "/" + resource)
	DirAccess.remove_absolute(panel.directory)
	panel.queue_free()
	board.queue_free()
	await process_frame
	print("Termling review UI passed: toggle, no preselection, group exclusion, individual consent, keyboard, confirm, apply, filters")
	quit()
