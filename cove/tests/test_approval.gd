# Headless test of the approval card. Driven by test_approval.py, which writes a
# request into <dir>/approvals and checks the decision this leaves behind.
# godot --headless --path cove --script res://tests/test_approval.gd -- <dir>
extends SceneTree

const Card := preload("res://scripts/ApprovalDialog.gd")


func _init() -> void:
	call_deferred("_run")


func _fail(msg: String) -> void:
	printerr("APPROVAL CARD FAIL: " + msg)
	quit(1)


func _run() -> void:
	root.size = Vector2i(1280, 900)
	var args := OS.get_cmdline_user_args()
	if args.is_empty():
		_fail("pass the cove dir after --")
		return
	var card := Card.new()
	card.directory = args[0]
	card.spawn_executor = false
	root.add_child(card)
	await process_frame
	card.scan()
	await process_frame
	if not card.is_open() or card.pending() != 1:
		_fail("card not shown for the pending request (pending=%d)" % card.pending())
		return
	# Keys stay with the terminal until the card is clicked.
	var key := InputEventKey.new()
	key.keycode = KEY_ESCAPE
	key.pressed = true
	if card.owns_event(key):
		_fail("card took the keyboard without a click")
		return
	# A click right as it appears does nothing (the guard).
	if card.decide(true):
		_fail("decided inside the click guard")
		return
	card._shown_ms -= 2000
	card.untick("cove-4")
	if card.decide(true, 30) != true:
		_fail("approve failed")
		return
	var f := FileAccess.open("%s/approvals/%s.decision.json" % [args[0], card._decided.keys()[0]], FileAccess.READ)
	if f == null:
		_fail("no decision file")
		return
	var d = JSON.parse_string(f.get_as_text())
	if not (d is Dictionary) or d.decision != "approve" or d.sessions != ["cove-3"]:
		_fail("bad decision " + str(d))
		return
	await process_frame
	if card.is_open():
		_fail("card still open after the decision")
		return
	print("APPROVAL CARD OK")
	quit(0)
