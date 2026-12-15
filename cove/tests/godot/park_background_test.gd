# Headless check that drafting, parking and unparking run behind the chip and
# leave the board's input alone.  godot --headless --path . -s tests/godot/park_background_test.gd
extends SceneTree

class FakePark extends "res://scripts/ParkDialog.gd":
	var reply := {}
	func _worker(args: Array, out: String) -> int:
		if args[0] == "poll":
			return -1
		var f := FileAccess.open(out, FileAccess.WRITE)
		f.store_string(JSON.stringify(reply))
		f.close()
		return OS.create_process("/bin/sleep", ["1.5"])

var fails := 0

func check(ok: bool, what: String) -> void:
	print(("ok   " if ok else "FAIL ") + what)
	if not ok:
		fails += 1

func wait_done(d) -> void:
	var t := Time.get_ticks_msec()
	while d.busy() and Time.get_ticks_msec() - t < 8000:
		await process_frame
	for i in 3:
		await process_frame

func key_event() -> InputEventKey:
	var e := InputEventKey.new()
	e.keycode = KEY_A
	e.pressed = true
	return e

func _initialize() -> void:
	var d := FakePark.new()
	d.directory = OS.get_temp_dir()
	root.add_child(d)
	await process_frame
	# a pick with one ticked termling
	d._stage = "pick"
	d._cands = [{"session": "cove-1", "name": "one"}]
	var cb := CheckBox.new()
	cb.button_pressed = true
	d._rows = {"cove-1": cb}
	d.reply = {"ok": true, "title": "Proj", "next_step": "do it", "note": "n",
		"termlings": [{"session": "cove-1", "name": "one", "note_source": "agent"}]}
	d._draft_selected()
	check(d._stage == "drafting" and not d.is_open() and d._chip.visible, "drafting runs hidden, chip shown")
	check(not d.owns_event(key_event()), "board keeps the keyboard while drafting")
	await wait_done(d)
	check(d._stage == "confirm" and not d.is_open(), "note ready: panel stays hidden")
	check(d._chip.visible and "ready" in d._chip.text, "chip says the note is ready: " + d._chip.text)
	check(d.get_viewport().gui_get_focus_owner() == null, "hidden form took no focus")
	d._reveal()
	check(d.is_open() and d._stage == "confirm" and not d._chip.visible, "click opens the confirm form")
	d.reply = {"ok": true, "title": "Proj", "closed": {"cove-1": true}}
	d._park()
	check(d._stage == "parking" and not d.is_open(), "parking runs hidden")
	await wait_done(d)
	check(not d.is_open() and d._chip.visible and d._chip.text.begins_with("✓ Parked"), "result on the chip: " + d._chip.text)
	# a failure is a red chip, not a popup
	d.reply = {"ok": false, "error": "boom"}
	d._stage = "confirm"
	d._draft = {"termlings": []}
	d._show_confirm({"title": "P2", "next_step": "x", "note": "", "termlings": []})
	d._park()
	await wait_done(d)
	check(d._stage == "error" and not d.is_open() and "failed" in d._chip.text, "failure: chip, panel hidden")
	d._reveal()
	check(d.is_open(), "click shows the error")
	print("%d failed" % fails)
	quit(1 if fails else 0)
