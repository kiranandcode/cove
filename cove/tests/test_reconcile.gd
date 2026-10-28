extends SceneTree

const Cove := preload("res://scripts/Cove.gd")

class ScanTestCove extends Cove:
	var received: Array = []
	var applied := 0

	func _reconcile_with(ids: Array) -> void:
		received = ids

	func _apply_spawn_places() -> void:
		applied += 1


func _init() -> void:
	call_deferred("_run")


func _run() -> void:
	# Keep the node outside the tree: no live terminal, board, or state changes.
	var cove := ScanTestCove.new()
	cove._reconcile_poll()
	assert(cove.applied == 0)
	for i in 30:
		cove._reconcile_async()
		assert(cove._rc_thread != null)
		var scan := cove._rc_thread
		cove._reconcile_async()
		assert(cove._rc_thread == scan, "Do not overlap scans or discard a result")
		var deadline := Time.get_ticks_msec() + 10000
		while cove._rc_thread != null:
			assert(Time.get_ticks_msec() < deadline, "Scan did not finish")
			cove._reconcile_poll()
			await process_frame
		assert(cove.applied == i + 1)
		for id in cove.received:
			assert(typeof(id) == TYPE_INT)
		cove._reconcile_poll()
		assert(cove.applied == i + 1, "Apply each result only once")
	cove.free()
	print("Directory reconciliation passed: 30 scans")
	quit()
