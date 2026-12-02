extends SceneTree

const Review := preload("res://scripts/TermlingReview.gd")

class TestReview extends Review:
	var worker_args: Array = []
	func _worker(args: Array) -> int:
		worker_args = args
		return 99999999  # Never launch a close worker in this synthetic UI test.

func _init() -> void:
	call_deferred("_run")

func _run() -> void:
	root.size = Vector2i(1280, 900)
	var panel := TestReview.new()
	panel.directory = "/tmp/cove-review-ui-test-" + str(OS.get_process_id())
	panel.poll_resources = false
	root.add_child(panel)
	var review_id := "abcdef0123456789abcdef0123456789"
	var safe := {"session": "cove-1", "fingerprint": "a", "verdict": "close", "deterministic_verdict": "close", "closable": true, "busy": false}
	var dirty := {"session": "cove-2", "fingerprint": "b", "verdict": "close", "deterministic_verdict": "check", "closable": true, "busy": false}
	assert(panel._write(panel.directory + "/review-current.json", {"review_id": review_id, "inventory": [safe, dirty]}))
	panel.show_review()
	assert(panel._dialog.visible)
	panel._group_decide("close", "close")
	assert(panel._accepted.get("cove-1", false))
	assert(not panel._accepted.get("cove-2", false), "Group selection must skip dirty/uncertain work")
	var prefix := panel.directory + "/reviews/" + review_id
	assert(not FileAccess.file_exists(prefix + ".cove-1.approval.json"), "Selecting is not applying")
	# Actual keyboard navigation: j selects the second row, space accepts it individually.
	var key := InputEventKey.new()
	key.pressed = true
	key.keycode = KEY_J
	panel._key_input(key)
	assert(panel._selected == 1)
	key.keycode = KEY_SPACE
	panel._key_input(key)
	assert(panel._accepted.get("cove-2", false))
	panel._set_accepted(0, false, "individual")
	key.keycode = KEY_ENTER
	panel._key_input(key)
	assert(panel.worker_args[0] == "--apply")
	var request := panel._read(panel.worker_args[1])
	assert(request.ids == ["cove-2"], "Only accepted sessions reach Python")
	var approval := panel._read(prefix + ".cove-2.approval.json")
	assert(approval.scope == "individual" and approval.decision == "close")
	assert(panel._read(prefix + ".cove-1.approval.json").decision == "reject")
	panel._applying = false
	# Exercise bound group button callbacks.
	var invoked := false
	for child in panel._rows.get_children():
		if child is HBoxContainer:
			for button in child.get_children():
				if button is Button and button.text == "Accept group: close clear cases":
					button.pressed.emit()
					invoked = true
	assert(invoked and panel._scopes["cove-1"] == "group")
	for file in DirAccess.get_files_at(panel.directory + "/reviews"):
		DirAccess.remove_absolute(panel.directory + "/reviews/" + file)
	DirAccess.remove_absolute(panel.directory + "/reviews")
	DirAccess.remove_absolute(panel.directory + "/review-current.json")
	DirAccess.remove_absolute(panel.directory)
	panel.queue_free()
	await process_frame
	print("Termling review UI passed: group exclusion, individual consent, keyboard, apply, button callbacks")
	quit()
